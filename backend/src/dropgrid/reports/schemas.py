from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

Bucket = Literal["gte300", "lt300", "unavailable"]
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
    threshold: Literal[300] = 300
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
