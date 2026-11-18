"""Pydantic request/response models."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Status = Literal["fault", "recover"]


class ServiceIn(BaseModel):
    name: str = Field(..., min_length=1, description="Unique service name")
    dependencies: list[str] = Field(
        default_factory=list,
        description="Names of upstream services this service depends on",
    )


class GraphPayload(BaseModel):
    version: Optional[str] = Field(
        default=None, description="Optional caller-supplied graph version label"
    )
    services: list[ServiceIn] = Field(
        ..., min_length=1, description="Full dependency graph (whole-version replace)"
    )


class ReportPayload(BaseModel):
    service: str = Field(..., min_length=1)
    seq: int = Field(..., gt=0, description="Strictly positive, increasing per service")
    status: Status
    term: Optional[int] = Field(
        default=None,
        gt=0,
        description=(
            "Lease term issued by /services/{service}/lease/claim. Required once "
            "the service has been leased; must be the current, unexpired term."
        ),
    )
    collector_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "Optional collector identity. When supplied it must be the current "
            "lease holder; the term alone is sufficient fence for coverage."
        ),
    )


class LeaseClaimPayload(BaseModel):
    collector_id: str = Field(
        ..., min_length=1, max_length=200, description="Stable identity of the collecting instance"
    )
    ttl_seconds: float = Field(
        default=30.0,
        gt=0,
        le=86400,
        description="Requested lease lifetime; capped by the server maximum",
    )


class LeaseRenewPayload(BaseModel):
    collector_id: str = Field(..., min_length=1, max_length=200)
    term: int = Field(..., gt=0, description="Current lease term held by this collector")
    ttl_seconds: float = Field(default=30.0, gt=0, le=86400)


class LeaseResponse(BaseModel):
    service: str
    term: int
    collector_id: str
    expires_at: str
    expires_at_ms: int
    ttl_seconds: float
    server_now: str
    server_now_ms: int
    last_seq: int = Field(
        0, description="Last applied report seq for the service (0 when never reported)"
    )
    status: Optional[Literal["up", "down"]] = Field(
        None, description="Current recorded state, or null when never reported"
    )
    renewed: bool = False


class RootCause(BaseModel):
    service: str
    paths: list[list[str]]


class ActionableFault(BaseModel):
    service: str
    last_seq: int


class SuppressedFault(BaseModel):
    service: str
    last_seq: int
    root_causes: list[str]
    paths: list[list[str]]


class AlertsResponse(BaseModel):
    graph_revision: int
    graph_version: Optional[str]
    services: list[str]
    actionable_faults: list[ActionableFault]
    suppressed_faults: list[SuppressedFault]
    down_services: list[str]
    unreported_services: list[str]
    healthy_services: list[str]


class GraphResponse(BaseModel):
    revision: int
    version: Optional[str]
    committed_at: Optional[str]
    services: list[ServiceIn]


class ReportResponse(BaseModel):
    applied: bool
    duplicate: bool
    service: str
    seq: int
    status: Status
    current_status: Literal["up", "down"]
    last_seq: int


class ReplaceResponse(BaseModel):
    accepted: bool
    revision: int
    version: Optional[str]
    service_count: int
    edge_count: int
    preserved_state: list[str]
