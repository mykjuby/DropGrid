from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    trusted_proxy_enabled: bool = False
    trusted_proxy_key: SecretStr = SecretStr("")
    app_secret_key: SecretStr = SecretStr("")  # Fernet key for local Account credential encryption.
    database_url: SecretStr = SecretStr(
        "postgresql+asyncpg://dropgrid:dropgrid@localhost:5432/dropgrid"
    )
    telegram_bot_token: SecretStr | None = None
    backend_host: str = "0.0.0.0"
    backend_port: int = Field(default=8000, ge=1, le=65535)
    backend_url: str = "http://localhost:8000"
    frontend_origin: str = "http://localhost:5173"
    worker_poll_seconds: float = Field(default=10, gt=0)

    pixabay_api_key: SecretStr | None = None
    pinterest_search_enabled: bool = False
    pinterest_direct_enabled: bool = True
    pinterest_publication_enabled: bool = True
    account_campaign_send_quota: int = Field(default=100, ge=1, le=10000)
    photo_learned_ranker_min_choices: int = Field(default=100, ge=10)
    photo_learned_ranker_retrain_choices: int = Field(default=25, ge=1)
    photo_primary_min_candidates: int = Field(default=16, ge=1, le=32)
    photo_primary_target_candidates: int = Field(default=32, ge=16, le=40)
    photo_fallback_diversity_candidates: int = Field(default=0, ge=0, le=8)
    regional_own_archive_min_age_days: int = Field(default=365, ge=1, le=3650)
    community_discovery_schedule_enabled: bool = False
    community_discovery_max_queries: int = Field(default=12, ge=1, le=24)
    community_discovery_max_candidates: int = Field(default=30, ge=1, le=60)
    community_discovery_visual_candidates: int = Field(default=20, ge=0, le=30)
    community_discovery_photos_per_candidate: int = Field(default=8, ge=8, le=24)
    cross_community_reuse_enabled: bool = False
    apify_api_token: SecretStr | None = None
    pinterest_apify_actor: str = ""
    # Instagram profiles as a photo source, read via the official Graph API
    # (Business Discovery) on behalf of our own Business/Creator account.
    instagram_access_token: SecretStr | None = None
    instagram_business_account_id: str | None = Field(default=None, pattern=r"^\d{1,32}$")
    instagram_graph_version: str = Field(default="v23.0", pattern=r"^v\d{1,3}\.\d$")
    # The whole history of a profile is read once, up to this many photos (~250 KB each).
    instagram_max_photos_per_profile: int = Field(default=1000, ge=1, le=5000)
    # Like Pinterest: open public profile pages directly, without any token.
    instagram_direct_enabled: bool = True
    # Profiles the official API cannot read (personal ones) go through an Apify
    # Instagram scraper with APIFY_API_TOKEN; it can also be the only reader.
    instagram_apify_actor: str = Field(
        default="apify~instagram-post-scraper", pattern=r"^[A-Za-z0-9_-]+(?:[~/][A-Za-z0-9_-]+)?$"
    )
    instagram_sync_hours: int = Field(default=24, ge=1, le=720)
    media_storage_dir: Path = Path("media")
    # A photo used in one campaign is not offered to others until this long after its
    # last use (3 months), then it is available again.
    photo_reuse_after_days: int = Field(default=90, ge=1, le=3650)
    # None: within one campaign a photo may serve any number of communities it fits.
    photo_max_reuse_per_asset: int | None = Field(default=None, ge=1, le=10000)
    photo_search_cache_hours: int = Field(default=24, ge=24, le=168)
    photo_download_concurrency: int = Field(default=4, ge=1, le=6)
    campaign_reference_warmup_target: int = Field(default=12, ge=1, le=20)
    campaign_reference_recent_days: int = Field(default=180, ge=1, le=365)
    media_preparation_concurrency: int = Field(default=2, ge=1, le=4)
    vk_read_concurrency: int = Field(default=1, ge=1, le=3)
    photo_download_timeout_seconds: float = Field(default=10, gt=0, le=25)
    photo_download_spare: int = Field(default=3, ge=0, le=5)
    visual_embedding_enabled: bool = False
    visual_model_path: Path = Path("models/clip-vision-int8.onnx")

    @field_validator("media_storage_dir", mode="before")
    @classmethod
    def storage_directory(cls, value: object) -> object:
        return Path("media") if value == "" else value

    vk_api_version: str = "5.199"
    vk_write_enabled: bool = False
    vk_sender_campaign_id: UUID | None = None
    vk_sender_concurrency: int = Field(default=1, ge=1, le=4)
    vk_send_interval_seconds: float = Field(default=60, ge=1, le=86400)
    # Before a new suggestion the sender deletes this account's older unpublished ones there.
    vk_stale_suggestion_days: int = Field(default=5, ge=1, le=365)
    vk_test_allowed_community_ids: Annotated[frozenset[int], NoDecode] = frozenset()
    vk_test_access_token: SecretStr | None = None
    vk_test_account_id: UUID | None = None
    vk_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Multipart response may take longer than ordinary API reads; still bounded, no retry.
    vk_upload_timeout_seconds: float = Field(default=30, gt=0, le=120)
    vk_max_attempts: int = Field(default=3, ge=1, le=5)
    vk_min_interval_seconds: float = Field(default=1, ge=0.34)
    vk_max_photo_bytes: int = Field(default=10 * 1024 * 1024, gt=0, le=50 * 1024 * 1024)

    @field_validator("vk_api_version")
    @classmethod
    def api_version(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"5\.\d{1,3}", value):
            raise ValueError("Expected a VK API 5.x version")
        return value

    @field_validator("vk_test_allowed_community_ids", mode="before")
    @classmethod
    def community_allowlist(cls, value: object) -> frozenset[int]:
        if isinstance(value, str):
            try:
                ids = frozenset(int(item.strip()) for item in value.split(",") if item.strip())
            except ValueError:
                raise ValueError(
                    "Expected comma-separated positive community IDs, no wildcard"
                ) from None
        elif isinstance(value, (set, frozenset, list, tuple)):
            ids = frozenset(value)
        else:
            raise ValueError("Expected community IDs")
        if any(type(item) is not int or not 0 < item <= 2**63 - 1 for item in ids):
            raise ValueError("Community IDs must be positive 64-bit integers")
        return ids

    @field_validator("vk_test_account_id", mode="before")
    @classmethod
    def optional_account_id(cls, value: object) -> object:
        return None if value == "" else value
