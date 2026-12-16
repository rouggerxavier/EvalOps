"""Aggregate-only deletion inventory, and the request and status of an accepted deletion."""
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DeletionDependency(BaseModel):
    code: str
    count: int
    organization_id: str | None = None


class DeletionMembership(BaseModel):
    organization_id: str
    role: str
    last_owner: bool


class DeletionCost(BaseModel):
    period: str
    source: str
    known_cost_usd: Decimal
    unknown_cost_records: int = 0


class DeletionPreview(BaseModel):
    scope: Literal["project", "organization", "account"]
    target_id: str
    execution_available: bool = False
    resource_counts: dict[str, int]
    # What refuses the request today, and what survives it.
    pending: list[DeletionDependency] = Field(default_factory=list)
    kept_counts: dict[str, int] = Field(default_factory=dict)
    api_keys: dict[str, int] = Field(default_factory=dict)
    managed_file_references: int = 0
    memberships: list[DeletionMembership] = Field(default_factory=list)
    dependencies: list[DeletionDependency] = Field(default_factory=list)
    known_costs: list[DeletionCost] = Field(default_factory=list)
    excluded_scopes: list[str]
    limitations: list[str]


class DeletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm_slug: str = Field(min_length=1, max_length=255)


class DeletionOut(BaseModel):
    deletion_id: str
    scope: Literal["project", "organization"]
    target_id: str
    status: Literal["requested", "running", "blocked", "cancelled", "completed"]
    reason: str | None
    deleted_rows: int
    requested_at: datetime
    completed_at: datetime | None
