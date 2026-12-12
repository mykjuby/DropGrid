from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dropgrid.domain.enums import (
    AccountStatus,
    CampaignStatus,
    CategoryGender,
    GenderTag,
    SubmissionStatus,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class Identity:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Updated:
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Account(Identity, Updated, Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("vk_user_id", name="uq_accounts_vk_user_id"),
        CheckConstraint(
            "campaign_send_quota IS NULL OR campaign_send_quota > 0", name="quota_positive"
        ),
    )
    vk_user_id: Mapped[int | None] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(200))
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    campaign_send_quota: Mapped[int | None] = mapped_column(Integer)
    gender_tag: Mapped[GenderTag | None] = mapped_column(Enum(GenderTag, name="gender_tag"))
    status: Mapped[AccountStatus] = mapped_column(
        Enum(AccountStatus, name="account_status"), default=AccountStatus.active
    )
    encrypted_access_token: Mapped[str | None] = mapped_column(Text)
    vk_next_send_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who added the account ("tony" / "tima"); None for accounts added before this.
    owner: Mapped[str | None] = mapped_column(String(16))

    @property
    def token_configured(self) -> bool:
        return bool(self.encrypted_access_token)


class Community(Identity, Updated, Base):
    __tablename__ = "communities"
    vk_group_id: Mapped[int | None] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str | None] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(200))
    # VK community description, read during resolution; helps choose persona photos.
    description: Mapped[str | None] = mapped_column(Text)
    required_gender_tag: Mapped[GenderTag | None] = mapped_column(
        Enum(GenderTag, name="gender_tag")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    resolution_status: Mapped[str] = mapped_column(
        String(32), default="unresolved", server_default="unresolved"
    )
    resolution_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_error_code: Mapped[int | None] = mapped_column(Integer)


class Grid(Identity, Updated, Base):
    __tablename__ = "grids"
    name: Mapped[str] = mapped_column(String(200))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GridCommunity(Base):
    __tablename__ = "grid_communities"
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id"), primary_key=True)
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"), primary_key=True)
    # Keep the import category per grid without overwriting another grid's category.
    category: Mapped[str | None] = mapped_column(String(200))
    source_reference: Mapped[str | None] = mapped_column(String(64))
    comment: Mapped[str | None] = mapped_column(Text)
    content_hint: Mapped[str | None] = mapped_column(Text)
    region_key: Mapped[str | None] = mapped_column(String(64))
    region_codes: Mapped[list[str] | None] = mapped_column(ARRAY(String(3)))
    discovery_provenance: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class GridCategoryGender(Updated, Base):
    """Operator-saved account gender for each grid category; sending allocates by it."""

    __tablename__ = "grid_category_genders"
    grid_id: Mapped[UUID] = mapped_column(
        ForeignKey("grids.id", ondelete="CASCADE"), primary_key=True
    )
    # "" stands for communities without a category heading: primary keys cannot be NULL.
    category: Mapped[str] = mapped_column(String(200), primary_key=True)
    gender: Mapped[CategoryGender] = mapped_column(Enum(CategoryGender, name="category_gender"))


class MediaAsset(Identity, Base):
    __tablename__ = "media_assets"
    __table_args__ = (
        CheckConstraint("usage_count >= 0", name="usage_count_nonnegative"),
        UniqueConstraint("provider", "provider_asset_id", name="uq_media_provider_asset"),
        UniqueConstraint("sha256", name="uq_media_sha256"),
        CheckConstraint("width IS NULL OR width > 0", name="width_positive"),
        CheckConstraint("height IS NULL OR height > 0", name="height_positive"),
        CheckConstraint("byte_size IS NULL OR byte_size > 0", name="byte_size_positive"),
    )
    storage_key: Mapped[str] = mapped_column(String(512))
    source_url: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(200))
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    usage_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    provider: Mapped[str | None] = mapped_column(String(50), index=True)
    provider_asset_id: Mapped[str | None] = mapped_column(String(100))
    creator_name: Mapped[str | None] = mapped_column(String(200))
    creator_url: Mapped[str | None] = mapped_column(Text)
    license_code: Mapped[str | None] = mapped_column(String(100))
    license_name: Mapped[str | None] = mapped_column(String(200))
    license_url: Mapped[str | None] = mapped_column(Text)
    attribution_text: Mapped[str | None] = mapped_column(Text)
    requires_publication_attribution: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    mime_type: Mapped[str | None] = mapped_column(String(100))
    byte_size: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    perceptual_hash: Mapped[str | None] = mapped_column(String(16), index=True)
    visual_embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    visual_embedding_model: Mapped[str | None] = mapped_column(String(200))
    visual_embedding_dimensions: Mapped[int | None] = mapped_column(Integer)


class CommunityContentProfile(Updated, Base):
    __tablename__ = "community_content_profiles"
    __table_args__ = (
        CheckConstraint(
            "reference_target_count > 0 AND reference_target_count <= 300", name="target_bound"
        ),
        CheckConstraint("archive_reuse_min_age_days >= 0", name="reuse_age_nonnegative"),
        CheckConstraint(
            "archive_reuse_max_age_days > archive_reuse_min_age_days "
            "AND archive_reuse_max_age_days <= 3650",
            name="reuse_window",
        ),
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"), primary_key=True)
    desired_content: Mapped[str | None] = mapped_column(Text)
    avoid_content: Mapped[str | None] = mapped_column(Text)
    style_notes: Mapped[str | None] = mapped_column(Text)
    reference_target_count: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    archive_reuse_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    archive_reuse_min_age_days: Mapped[int] = mapped_column(
        Integer, default=180, server_default="180"
    )
    archive_reuse_max_age_days: Mapped[int] = mapped_column(
        Integer, default=540, server_default="540"
    )
    archive_last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archive_lease_token: Mapped[UUID | None] = mapped_column()
    archive_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    preview_lease_token: Mapped[UUID | None]
    preview_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    references_last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sync_lease_token: Mapped[UUID | None] = mapped_column()
    sync_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CommunityReferencePhoto(Identity, Base):
    __tablename__ = "community_reference_photos"
    __table_args__ = (
        UniqueConstraint(
            "community_id", "vk_photo_owner_id", "vk_photo_id", name="uq_community_reference_photo"
        ),
        Index("ix_community_reference_photos_posted_at", "community_id", "posted_at"),
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"), index=True)
    vk_post_id: Mapped[int] = mapped_column(BigInteger)
    vk_photo_owner_id: Mapped[int] = mapped_column(BigInteger)
    vk_photo_id: Mapped[int] = mapped_column(BigInteger)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_url: Mapped[str | None] = mapped_column(Text)
    storage_key: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(CHAR(64))
    perceptual_hash: Mapped[str | None] = mapped_column(String(16))
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    embedding_dimensions: Mapped[int | None] = mapped_column(Integer)
    is_style_reference: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    archive_discovered: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    reuse_eligible: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    reference_role: Mapped[str] = mapped_column(String(12), default="core", server_default="core")
    reference_cluster_size: Mapped[int | None] = mapped_column(Integer)
    reference_role_reason: Mapped[str] = mapped_column(
        String(40), default="density", server_default="density"
    )
    reference_density: Mapped[float | None] = mapped_column(Float)
    reference_nearest_similarity: Mapped[float | None] = mapped_column(Float)
    reference_duplicate: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )


class PhotoSearchCache(Base):
    __tablename__ = "photo_search_cache"
    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    candidates: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_token: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MediaProviderImport(Base):
    __tablename__ = "media_provider_imports"
    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    provider_asset_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    media_asset_id: Mapped[UUID] = mapped_column(ForeignKey("media_assets.id"), index=True)
    source_url: Mapped[str] = mapped_column(Text)
    creator_name: Mapped[str] = mapped_column(String(200))
    creator_url: Mapped[str | None] = mapped_column(Text)
    license_code: Mapped[str] = mapped_column(String(100))
    source_community_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("communities.id"), index=True
    )
    source_post_id: Mapped[int | None] = mapped_column(BigInteger)
    source_photo_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    source_photo_id: Mapped[int | None] = mapped_column(BigInteger)
    source_posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    source_perceptual_hash: Mapped[str | None] = mapped_column(String(16))
    source_embedding: Mapped[str | None] = mapped_column(Text)
    source_embedding_model: Mapped[str | None] = mapped_column(String(100))
    source_embedding_dimensions: Mapped[int | None] = mapped_column(Integer)
    image_source_url: Mapped[str | None] = mapped_column(Text)
    retrieval_query: Mapped[str | None] = mapped_column(String(100))


class CommunityPhotoFeedback(Base):
    __tablename__ = "community_photo_feedback"
    __table_args__ = (CheckConstraint("rating IN ('like', 'dislike')", name="feedback_rating"),)
    community_id: Mapped[UUID] = mapped_column(
        ForeignKey("communities.id", ondelete="CASCADE"), primary_key=True
    )
    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    source_identity: Mapped[str] = mapped_column(String(100), primary_key=True)
    rating: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CommunityMediaUsage(Identity, Base):
    __tablename__ = "community_media_usage"
    __table_args__ = (
        UniqueConstraint(
            "community_id",
            "source_provider",
            "source_identity",
            name="uq_community_media_usage_source",
        ),
        CheckConstraint("use_count > 0", name="use_count_positive"),
        Index("ix_community_media_usage_recent", "community_id", "last_used_at"),
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"))
    media_asset_id: Mapped[UUID | None] = mapped_column(ForeignKey("media_assets.id"))
    source_provider: Mapped[str] = mapped_column(String(50))
    source_identity: Mapped[str] = mapped_column(String(100))
    sha256: Mapped[str | None] = mapped_column(CHAR(64))
    perceptual_hash: Mapped[str | None] = mapped_column(String(16))
    first_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(Integer, default=1)
    last_submission_id: Mapped[UUID | None] = mapped_column(ForeignKey("submissions.id"))


class PhotoProviderState(Base):
    __tablename__ = "photo_provider_state"
    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    next_request_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interval_seconds: Mapped[float] = mapped_column(default=1.0)


class PhotoPlanLease(Base):
    __tablename__ = "photo_plan_leases"
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("campaigns.id"), primary_key=True)
    token: Mapped[UUID] = mapped_column()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Campaign(Identity, Base):
    __tablename__ = "campaigns"
    __table_args__ = (CheckConstraint("publication_check_hours > 0", name="check_hours_positive"),)
    name: Mapped[str] = mapped_column(String(200))
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id"), index=True)
    track_url: Mapped[str] = mapped_column(Text)
    track_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    track_audio_id: Mapped[int | None] = mapped_column(BigInteger)
    # Pinned only from an exact requested audio ID in a verified receipt.
    # No URLs, access keys or raw VK objects.
    vk_audio_fingerprint: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    caption: Mapped[str | None] = mapped_column(Text)
    status: Mapped[CampaignStatus] = mapped_column(
        Enum(CampaignStatus, name="campaign_status"), default=CampaignStatus.draft
    )
    account_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    is_dry_run: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Chosen at preparation: False only selects photos, True also suggests the posts.
    auto_send: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    dry_run_scope: Mapped[list[str] | None] = mapped_column(JSONB)
    photo_review_mode: Mapped[str] = mapped_column(
        String(24), default="AUTO", server_default="AUTO"
    )
    preparation_state: Mapped[str] = mapped_column(
        String(24), default="legacy", server_default="legacy"
    )
    publication_check_hours: Mapped[int] = mapped_column(Integer, default=72)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Deleted campaigns disappear from the product but keep their rows: their photos
    # still count as used, so photos never repeat across campaigns.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CampaignReport(Identity, Base):
    __tablename__ = "campaign_reports"
    __table_args__ = (
        CheckConstraint("min_views >= 0 AND view_threshold > min_views", name="view_bounds_valid"),
        CheckConstraint("state IN ('collecting', 'ready', 'failed')", name="state_valid"),
        Index("ix_campaign_reports_campaign_created", "campaign_id", "created_at"),
        Index(
            "ix_campaign_reports_collecting",
            "campaign_id",
            unique=True,
            postgresql_where=text("state = 'collecting'"),
        ),
    )
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    campaign_name: Mapped[str] = mapped_column(String(200))
    min_views: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    view_threshold: Mapped[int] = mapped_column(Integer, default=300, server_default="300")
    state: Mapped[str] = mapped_column(String(20), default="collecting")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    duplicates_omitted: Mapped[int] = mapped_column(Integer, default=0)
    entries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)


class Submission(Identity, Updated, Base):
    __tablename__ = "submissions"
    __table_args__ = (
        UniqueConstraint("campaign_id", "community_id", name="uq_submission_campaign_community"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_nonnegative"),
        Index("ix_submissions_monitor_due", "status", "vk_next_check_at"),
        Index("ix_submissions_send_due", "status", "vk_send_next_at"),
        Index("ix_submissions_vk_receipt", "account_id", "vk_suggested_post_id", "community_id"),
    )
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("campaigns.id"), index=True)
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"))
    account_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    media_asset_id: Mapped[UUID | None] = mapped_column(ForeignKey("media_assets.id"))
    status: Mapped[SubmissionStatus] = mapped_column(
        Enum(SubmissionStatus, name="submission_status"), default=SubmissionStatus.pending
    )
    ranking_model_version: Mapped[str] = mapped_column(
        String(100), default="deterministic-v1", server_default="deterministic-v1"
    )
    photo_source: Mapped[str | None] = mapped_column(String(50))
    photo_attention: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_post_url: Mapped[str | None] = mapped_column(Text)
    vk_suggested_post_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_suggested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_canonical_photo_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_canonical_photo_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_audio_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_audio_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_published_post_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_publication_detected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_monitor_lease_token: Mapped[UUID | None] = mapped_column()
    vk_monitor_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_monitor_evidence: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    vk_send_phase: Mapped[str | None] = mapped_column(String(32))
    vk_send_guid: Mapped[UUID | None]
    vk_send_lease_token: Mapped[UUID | None]
    vk_send_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_send_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_send_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vk_send_receipt_post_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_photo_upload_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_photo_upload_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_send_readback_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Position in the campaign's account-by-account send sequence, fixed at start.
    send_order: Mapped[int | None] = mapped_column(Integer)


class VKNotificationCursor(Base):
    __tablename__ = "vk_notification_cursors"
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_token: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MediaPreparationJob(Identity, Updated, Base):
    __tablename__ = "media_preparation_jobs"
    __table_args__ = (
        UniqueConstraint("grid_id", "community_id", "account_id", name="uq_media_prep_context"),
        CheckConstraint(
            "state IN ('queued', 'running', 'ready', 'failed', 'transient')", name="state"
        ),
        Index("ix_media_prep_claim", "state", "lease_until"),
    )
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id", ondelete="CASCADE"))
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id", ondelete="CASCADE"))
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"))
    state: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(64))


class ReferenceSyncJob(Identity, Updated, Base):
    __tablename__ = "reference_sync_jobs"
    __table_args__ = (
        Index(
            "ix_reference_sync_jobs_active",
            "community_id",
            unique=True,
            postgresql_where=text("state NOT IN ('ready', 'failed')"),
        ),
        Index("ix_reference_sync_jobs_due", "state", "lease_until"),
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id", ondelete="CASCADE"))
    account_id: Mapped[UUID | None] = mapped_column(ForeignKey("accounts.id"))
    target_count: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24), default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    progress: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(80))


class InstagramProfile(Identity, Updated, Base):
    """An Instagram profile an operator listed as a photo source."""

    __tablename__ = "instagram_profiles"
    username: Mapped[str] = mapped_column(String(30), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # pending -> ready | error (error_code says why); syncing while being read.
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    error_code: Mapped[str | None] = mapped_column(String(80))
    added_by: Mapped[str | None] = mapped_column(String(16))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When all of the profile's posts were read once; later reads take only new posts.
    full_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Where an unfinished reading of the history continues (official API paging).
    history_cursor: Mapped[str | None] = mapped_column(String(1024))
    sync_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    photo_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Mean CLIP embedding of the profile's photos: which communities it fits.
    centroid: Mapped[bytes | None] = mapped_column(LargeBinary)
    centroid_model: Mapped[str | None] = mapped_column(String(200))
    centroid_dimensions: Mapped[int | None] = mapped_column(Integer)


class InstagramPhoto(Identity, Base):
    """One photo of a listed profile, stored as a MediaAsset (provider "instagram")."""

    __tablename__ = "instagram_photos"
    profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("instagram_profiles.id", ondelete="CASCADE"), index=True
    )
    # Post id, or "post:child" for a carousel photo.
    media_id: Mapped[str] = mapped_column(String(100), unique=True)
    permalink: Mapped[str] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    media_asset_id: Mapped[UUID] = mapped_column(ForeignKey("media_assets.id"), index=True)


class PhotoPreviewCache(Identity, Updated, Base):
    """Preview bytes only; no FK to MediaAsset, Campaign or Submission."""

    __tablename__ = "photo_preview_cache"
    __table_args__ = (UniqueConstraint("provider", "provider_asset_id", name="uq_preview_pin"),)
    provider: Mapped[str] = mapped_column(String(50))
    provider_asset_id: Mapped[str] = mapped_column(String(100))
    candidate: Mapped[dict[str, object]] = mapped_column(JSONB)
    storage_key: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(CHAR(64))
    perceptual_hash: Mapped[str] = mapped_column(String(16))
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    embedding_dimensions: Mapped[int | None] = mapped_column(Integer)


class PhotoOperationJob(Identity, Updated, Base):
    """One bounded read-only queue for archive and preview operations."""

    __tablename__ = "photo_operation_jobs"
    __table_args__ = (
        CheckConstraint("kind IN ('archive', 'preview')", name="kind"),
        CheckConstraint("state IN ('queued', 'running', 'ready', 'failed')", name="state"),
        Index(
            "ix_photo_operation_active",
            "community_id",
            unique=True,
            postgresql_where=text("state NOT IN ('ready', 'failed')"),
        ),
        Index("ix_photo_operation_due", "state", "lease_until"),
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    stage: Mapped[str] = mapped_column(String(32), default="queued", server_default="queued")
    current: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total: Mapped[int | None] = mapped_column(Integer)
    counters: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, default=dict, server_default="{}")
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(80))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CampaignAccount(Base):
    __tablename__ = "campaign_accounts"
    __table_args__ = (CheckConstraint("max_submissions > 0", name="quota_positive"),)
    campaign_id: Mapped[UUID] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True
    )
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    max_submissions: Mapped[int] = mapped_column(Integer, default=100)
    assigned_count: Mapped[int] = mapped_column(Integer, default=0)
    # A girl's account: sends dating/selfie publics with her photos first, then the rest.
    persona: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class AccountPersonaPhoto(Base):
    """Photos of the girl behind an account, for its dating/selfie publics.

    Any number of selfies and other photos; at least one of each before sending. A photo
    belongs to exactly one account (one VK token): it is never sent by another.
    """

    __tablename__ = "account_persona_photos"
    __table_args__ = (
        UniqueConstraint("media_asset_id", name="uq_account_persona_photos_media_asset_id"),
        CheckConstraint("kind IN ('selfie', 'other')", name="kind_known"),
    )
    account_id: Mapped[UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    media_asset_id: Mapped[UUID] = mapped_column(ForeignKey("media_assets.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CampaignPreparationJob(Identity, Updated, Base):
    __tablename__ = "campaign_preparation_jobs"
    campaign_id: Mapped[UUID] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), unique=True
    )
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    state: Mapped[str] = mapped_column(String(24), default="queued")
    stage: Mapped[str] = mapped_column(String(40), default="communities")
    completed: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    submission_scope: Mapped[list[str] | None] = mapped_column(JSONB)


class PhotoReviewer(Identity, Base):
    __tablename__ = "photo_reviewers"
    display_name: Mapped[str] = mapped_column(String(100), unique=True)


class PhotoReviewBatch(Identity, Updated, Base):
    __tablename__ = "photo_review_batches"
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    created_by: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))
    state: Mapped[str] = mapped_column(String(20), default="open")
    target_count: Mapped[int] = mapped_column(Integer)
    current_position: Mapped[int] = mapped_column(Integer, default=0)
    current_filter: Mapped[str] = mapped_column(String(30), default="pending")


class PhotoReviewBatchItem(Base):
    __tablename__ = "photo_review_batch_items"
    __table_args__ = (
        UniqueConstraint("batch_id", "submission_id"),
        CheckConstraint(
            "state IN ('pending','confirmed','skipped','needs_attention')", name="review_state"
        ),
    )
    batch_id: Mapped[UUID] = mapped_column(
        ForeignKey("photo_review_batches.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    submission_id: Mapped[UUID] = mapped_column(ForeignKey("submissions.id", ondelete="CASCADE"))
    selection_session_id: Mapped[UUID] = mapped_column(ForeignKey("photo_selection_sessions.id"))
    automatic_rank: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24), default="pending")
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PhotoSelectionSession(Identity, Base):
    __tablename__ = "photo_selection_sessions"
    campaign_id: Mapped[UUID] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    submission_id: Mapped[UUID] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), index=True
    )
    community_id: Mapped[UUID] = mapped_column(ForeignKey("communities.id"))
    category: Mapped[str | None] = mapped_column(String(200))
    content_hint: Mapped[str | None] = mapped_column(String(500))
    baseline_rank: Mapped[int] = mapped_column(Integer)
    proposed_rank: Mapped[int] = mapped_column(Integer)
    learned_rank: Mapped[int | None] = mapped_column(Integer)
    chosen_rank: Mapped[int | None] = mapped_column(Integer)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    ranking_model_version: Mapped[str] = mapped_column(String(100), default="deterministic-v1")
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))


class PhotoSelectionCandidate(Base):
    __tablename__ = "photo_selection_candidates"
    __table_args__ = (CheckConstraint("rank >= 1 AND rank <= 24", name="rank_bounded"),)
    selection_session_id: Mapped[UUID] = mapped_column(
        ForeignKey("photo_selection_sessions.id", ondelete="CASCADE"), primary_key=True
    )
    rank: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(50))
    source_identity: Mapped[str] = mapped_column(String(100))
    media_asset_id: Mapped[UUID | None] = mapped_column(ForeignKey("media_assets.id"))
    preview_id: Mapped[UUID | None] = mapped_column(ForeignKey("photo_preview_cache.id"))
    reference_id: Mapped[UUID | None] = mapped_column(ForeignKey("community_reference_photos.id"))
    features: Mapped[dict[str, object]] = mapped_column(JSONB)
    candidate: Mapped[dict[str, object]] = mapped_column(JSONB)
    displayed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    selected: Mapped[bool] = mapped_column(Boolean, default=False)
    operator_rating: Mapped[str | None] = mapped_column(String(10))


class PhotoRankingModel(Identity, Base):
    __tablename__ = "photo_ranking_models"
    state: Mapped[str] = mapped_column(String(20), default="queued")
    feature_schema_version: Mapped[int] = mapped_column(Integer, default=1)
    training_choices: Mapped[int] = mapped_column(Integer, default=0)
    trained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    coefficients: Mapped[list[float] | None] = mapped_column(JSONB)
    metrics: Mapped[dict[str, object] | None] = mapped_column(JSONB)


class PhotoRankingPreference(Base):
    """Former manual baseline/learned switch; ranking now follows the champion model."""

    __tablename__ = "photo_ranking_preferences"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(20), default="deterministic")


class CommunityDiscoveryRun(Identity, Updated, Base):
    __tablename__ = "community_discovery_runs"
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id"))
    account_id: Mapped[UUID] = mapped_column(ForeignKey("accounts.id"))
    scope_type: Mapped[str] = mapped_column(String(24))
    scope_value: Mapped[str | None] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(24), default="queued", server_default="queued")
    stage: Mapped[str] = mapped_column(String(32), default="searching", server_default="searching")
    queries: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    query_cursor: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    counters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(100))
    lease_token: Mapped[UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CommunityDiscoveryCandidate(Identity, Updated, Base):
    __tablename__ = "community_discovery_candidates"
    __table_args__ = (
        UniqueConstraint("grid_id", "vk_group_id", name="uq_discovery_grid_vk_id"),
        UniqueConstraint("grid_id", "domain", name="uq_discovery_grid_domain"),
    )
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id"))
    vk_group_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    suggested_category: Mapped[str | None] = mapped_column(String(200))
    suggested_region_key: Mapped[str | None] = mapped_column(String(64))
    found_by_queries: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    seed_community_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    topic_score: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    visual_score: Mapped[float | None] = mapped_column(Float)
    region_score: Mapped[float | None] = mapped_column(Float)
    activity_score: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    graph_score: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    final_score: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(24), default="new", server_default="new")
    classification: Mapped[str] = mapped_column(String(24), default="new", server_default="new")
    analysis_state: Mapped[str] = mapped_column(
        String(24), default="pending", server_default="pending"
    )
    reason: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    previews: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    visual_centroid: Mapped[bytes | None] = mapped_column(LargeBinary)
    visual_model: Mapped[str | None] = mapped_column(String(200))
    visual_dimensions: Mapped[int | None] = mapped_column(Integer)
    human_status: Mapped[str | None] = mapped_column(String(20))
    human_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    human_reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))
    approved_community_id: Mapped[UUID | None] = mapped_column(ForeignKey("communities.id"))


class CommunityDiscoveryEvidence(Base):
    __tablename__ = "community_discovery_evidence"
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("community_discovery_runs.id", ondelete="CASCADE"), primary_key=True
    )
    candidate_id: Mapped[UUID] = mapped_column(
        ForeignKey("community_discovery_candidates.id", ondelete="CASCADE"), primary_key=True
    )
    queries: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    seed_community_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    analysis_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


def _grid_region_context(mapper, connection, row: GridCommunity) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy import inspect

    from dropgrid.photos.regions import parse_region

    state = inspect(row)
    if (
        state.attrs.category.history.has_changes()
        and not state.attrs.region_key.history.has_changes()
    ):
        region = parse_region(row.category)
        row.region_key = region.region_key if region else None
        row.region_codes = list(region.region_codes) if region else None


from sqlalchemy import event  # noqa: E402

event.listen(GridCommunity, "before_insert", _grid_region_context)
event.listen(GridCommunity, "before_update", _grid_region_context)


class CommunityReviewBatch(Identity, Updated, Base):
    __tablename__ = "community_review_batches"
    grid_id: Mapped[UUID] = mapped_column(ForeignKey("grids.id"))
    name: Mapped[str] = mapped_column(String(200))
    state: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    created_by: Mapped[UUID | None] = mapped_column(ForeignKey("photo_reviewers.id"))


class CommunityReviewBatchItem(Base):
    __tablename__ = "community_review_batch_items"
    __table_args__ = (UniqueConstraint("batch_id", "candidate_id"),)
    batch_id: Mapped[UUID] = mapped_column(
        ForeignKey("community_review_batches.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    candidate_id: Mapped[UUID] = mapped_column(ForeignKey("community_discovery_candidates.id"))
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("community_discovery_runs.id"))


class CommunityReviewCursor(Base):
    __tablename__ = "community_review_cursors"
    batch_id: Mapped[UUID] = mapped_column(
        ForeignKey("community_review_batches.id", ondelete="CASCADE"), primary_key=True
    )
    reviewer_id: Mapped[UUID] = mapped_column(ForeignKey("photo_reviewers.id"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    mode: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")


class CommunityReviewDecision(Base):
    __tablename__ = "community_review_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["batch_id", "position"],
            ["community_review_batch_items.batch_id", "community_review_batch_items.position"],
            ondelete="CASCADE",
        ),
    )
    batch_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    reviewer_id: Mapped[UUID] = mapped_column(ForeignKey("photo_reviewers.id"), primary_key=True)
    decision: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class CommunityReviewEvent(Identity, Base):
    __tablename__ = "community_review_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["batch_id", "position"],
            ["community_review_batch_items.batch_id", "community_review_batch_items.position"],
            ondelete="CASCADE",
        ),
    )
    batch_id: Mapped[UUID] = mapped_column()
    position: Mapped[int] = mapped_column(Integer)
    reviewer_id: Mapped[UUID] = mapped_column(ForeignKey("photo_reviewers.id"))
    decision: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(String(64))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revision: Mapped[int] = mapped_column(Integer)


class DiscoveryCacheState(Base):
    __tablename__ = "discovery_cache_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    evicted_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cleaned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
