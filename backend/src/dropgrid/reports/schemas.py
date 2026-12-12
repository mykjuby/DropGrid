from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

Bucket = Literal["gte300", "lt300", "unavailable", "excluded"]
Reason = Literal[
    "not_checked",
    "identity_missing",
    "credentials_unavailable",
    "post_unavailable",
    "views_unavailable",
    "vk_unavailable",
    "timeout",
    "interrupted",
]


class ReportOptions(BaseModel):
    min_views: int = Field(default=0, ge=0, le=2_147_483_646, strict=True)
    threshold: int = Field(default=300, ge=1, le=2_147_483_647, strict=True)

    @model_validator(mode="after")
    def ordered_bounds(self) -> "ReportOptions":
        if self.threshold <= self.min_views:
            raise ValueError("Threshold must be greater than minimum views")
        return self


class ReportEntry(BaseModel):
    community_name: str
    community_domain: str
    post_url: str | None
    published_at: datetime | None
    views: int | None = Field(default=None, ge=0)
    checked_at: datetime | None = None
    bucket: Bucket = "unavailable"
    reason: Reason | None = None
    track_warning: bool = False


class ReportSummary(BaseModel):
    id: UUID
    campaign_id: UUID
    campaign_name: str
    state: Literal["collecting", "ready", "failed"]
    threshold: int = 300
    min_views: int = 0
    excluded_count: int = 0
    created_at: datetime
    finished_at: datetime | None
    error_code: str | None
    published_count: int
    gte300_count: int
    lt300_count: int
    unavailable_count: int
    total_views: int
    duplicates_omitted: int


class ReportRead(ReportSummary):
    entries: list[ReportEntry]
