from typing import Any, Literal

from pydantic import BaseModel, Field

from game_box.app.schemas.common import ConflictPolicyType, GameTarget


class BulkOperationRequest(BaseModel):
    """Payload for library-wide /api/v1/operations/{sync,update,verify} actions."""

    targets: list[GameTarget] | None = None
    scope: Literal["targets", "all"] = "all"
    conflict_policy: ConflictPolicyType | None = None


class BulkIgnoreOperationRequest(BaseModel):
    """Payload for POST /api/v1/operations/ignores requiring explicit targets."""

    targets: list[GameTarget] = Field(..., min_length=1)
    conflict_policy: ConflictPolicyType | None = None


class ManifestEntriesRequest(BaseModel):
    """Payload for POST /api/v1/manifests/entries."""

    targets: list[GameTarget]
    reload: bool = False


class ManifestEntriesResponse(BaseModel):
    """Response payload for POST /api/v1/manifests/entries."""

    entries: list[dict[str, Any]]
    missing: list[dict[str, str]]


class ModuleOperationItem(BaseModel):
    """Metadata describing an exposed global or platform module operation."""

    id: str
    label: str
    module: str
    scope: Literal["global", "platform"]
    category: str


class ModuleOperationsResponse(BaseModel):
    """Response payload for GET /api/v1/modules."""

    operations: list[ModuleOperationItem]


class ModuleRunRequest(BaseModel):
    """Payload for POST /api/v1/modules/run."""

    module: str | None = None
    action: str = Field(..., min_length=1)
    source_id: str | None = None
    game_id: str | None = None
    conflict_policy: ConflictPolicyType | None = None
