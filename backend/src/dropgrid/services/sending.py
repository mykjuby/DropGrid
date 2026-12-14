"""Durable VK suggestion sender. A persisted write boundary is never replayed."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import and_, exists, func, literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from dropgrid.config import Settings
from dropgrid.db.models import (
    Account,
    AccountPersonaPhoto,
    Campaign,
    CampaignAccount,
    Community,
    MediaAsset,
    PhotoSelectionCandidate,
    PhotoSelectionSession,
    Submission,
    utcnow,
)
from dropgrid.domain.enums import (
    CAMPAIGN_COMMUNITY_EXCLUDED,
    AccountStatus,
    CampaignStatus,
    SubmissionStatus,
)
from dropgrid.domain.personas import PERSONA_KINDS, PERSONA_PROVIDER
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.credentials import TokenProvider
from dropgrid.integrations.vk.errors import (
    VKAPIError,
    VKError,
    VKInputError,
    VKPermissionError,
    VKProtocolError,
    VKRateLimitError,
    VKTransportError,
    VKUploadResponseError,
    VKWriteDisabledError,
)
from dropgrid.integrations.vk.helpers import build_suggested_post_request
from dropgrid.integrations.vk.media import checked_media
from dropgrid.integrations.vk.models import VKAttachment, WallPostDetails, WallPostReceipt
from dropgrid.integrations.vk.photos import WallPhotoUploader
from dropgrid.photos.domain import Deduplicator
from dropgrid.photos.images import MediaStorage
from dropgrid.photos.rotation import COMMUNITY_COOLDOWN_DAYS, community_usage, recently_used
from dropgrid.services.account_pools import (
    CATEGORY_UNASSIGNED,
    PERSONA_ACCOUNT_MISSING,
    compatible,
    distribute,
    persona_accounts,
    persona_pins,
    pool,
    required_gender,
    save_pool,
)
from dropgrid.services.campaigns import locked_campaign
from dropgrid.services.catalog import ConflictError, NotFoundError, get_entity
from dropgrid.services.category_genders import UNPLACED, Placement, placements
from dropgrid.services.publication import record_suggested_submission
from dropgrid.services.vk_audio_identity import verify_suggestion_receipt

LEASE = timedelta(minutes=15)
# A campaign waiting for accounts, categories or girl photos is rechecked this often:
# its preflight reads every prepared photo file.
AUTOSTART_RECHECK = timedelta(minutes=10)
MAX_UPLOAD_ATTEMPTS = 3
UPLOAD_RETRY_BASE_SECONDS = 15 * 60
MAX_READBACK_ATTEMPTS = 6
PRE_WALL = {"queued", "claimed", "photo_uploaded"}
READBACK = {"receipt_received", "readback_pending"}
logger = logging.getLogger(__name__)


def stale_suggestions(
    posts: list[WallPostDetails], group_id: int, author_id: int, cutoff: datetime
) -> list[WallPostDetails]:
    """The author's own still-pending suggestions in this community posted before cutoff."""
    return [
        post
        for post in posts
        if post.post_type == "suggest"
        and post.owner_id == -group_id
        and post.from_id == author_id
        and post.date is not None
        and post.date < cutoff.timestamp()
        and post.id > 0
    ]


async def record_withdrawn(
    sessions: async_sessionmaker[AsyncSession], community_id: UUID, account_id: UUID, post_id: int
) -> None:
    """A deleted suggestion leaves publication monitoring as never published."""
    async with sessions() as session, session.begin():
        for row in (
            await session.scalars(
                select(Submission)
                .where(
                    Submission.community_id == community_id,
                    Submission.account_id == account_id,
                    Submission.vk_suggested_post_id == post_id,
                    Submission.status == SubmissionStatus.submitted,
                )
                .with_for_update()
            )
        ).all():
            row.status = SubmissionStatus.not_found
            row.error_code = "suggestion_withdrawn"
            row.error_message = "Unpublished suggestion deleted before a new one"
            row.vk_next_check_at = None
            row.vk_monitor_lease_token = row.vk_monitor_lease_until = None


def usable_account(account: Account) -> bool:
    return bool(
        account.status == AccountStatus.active
        and account.vk_user_id
        and account.encrypted_access_token
    )


def exclusion(
    community: Community, account: Account, placement: Placement | None = None
) -> str | None:
    if (
        not community.is_active
        or community.resolution_status != "resolved"
        or not community.vk_group_id
    ):
        return "community_unavailable"
    if not compatible(required_gender(community, placement), account):
        return "account_gender_mismatch"
    return None


async def preflight(
    session: AsyncSession,
    campaign_id: UUID,
    account_id: UUID | None,
    max_submissions: int | None,
    storage: MediaStorage,
    settings: Settings,
    *,
    account_ids: list[UUID] | None = None,
) -> tuple[dict[str, object], list[tuple[Submission, str | None]]]:
    campaign = await get_entity(session, Campaign, campaign_id)
    accounts = await pool(
        session, campaign_id, settings, account_ids or ([account_id] if account_id else None)
    )
    usable = sorted(
        ((a, quota, order) for a, quota, order in accounts if usable_account(a)),
        key=lambda item: (item[2], str(item[0].id)),
    )
    places = await placements(session, campaign.grid_id)
    girls = await persona_accounts(session, campaign_id)
    rows = (
        await session.execute(
            select(Submission, Community, MediaAsset)
            .join(Community, Submission.community_id == Community.id)
            .outerjoin(MediaAsset, Submission.media_asset_id == MediaAsset.id)
            .where(Submission.campaign_id == campaign_id)
            .order_by(Community.domain, Submission.id)
        )
    ).all()
    selected: list[tuple[Submission, str | None]] = []
    intended_rows: list[tuple[Submission, Community]] = []
    missing = invalid = assigned = unavailable = incompatible = eligible = 0
    persona_media_missing = 0
    checked: dict[UUID, bool] = {}
    for row, community, asset in rows:
        if row.status == SubmissionStatus.skipped and row.error_code == CAMPAIGN_COMMUNITY_EXCLUDED:
            selected.append((row, CAMPAIGN_COMMUNITY_EXCLUDED))
            continue
        reason = None
        if (
            not community.is_active
            or community.resolution_status != "resolved"
            or not community.vk_group_id
        ):
            reason = "community_unavailable"
            unavailable += 1
        elif (
            account_id
            and accounts
            and exclusion(community, accounts[0][0], places.get(community.id, UNPLACED))
        ):
            reason = "account_gender_mismatch"
            incompatible += 1
        else:
            eligible += 1
            if asset is None:
                # No photo was found: this community is skipped, the rest still go.
                reason = "media_missing"
                missing += 1
                persona_media_missing += int(places.get(community.id, UNPLACED).persona)
            elif max_submissions is not None and len(intended_rows) >= max_submissions:
                reason = "pilot_scope_excluded"
            else:
                intended_rows.append((row, community))
                assigned += 1
                if asset.id not in checked:
                    try:
                        if not asset.enabled:
                            raise VKInputError("media.asset", "MediaAsset disabled")
                        await asyncio.to_thread(
                            checked_media, asset, storage, settings.vk_max_photo_bytes
                        )
                        checked[asset.id] = True
                    except VKInputError:
                        checked[asset.id] = False
                invalid += int(not checked[asset.id])
        selected.append((row, reason))
    pins = await persona_pins(session, [row for row, _ in intended_rows], girls)
    allocation, failures = distribute(intended_rows, usable, places, girls, pins)
    # A girl's photo is only ever sent with her own account (VK token).
    personal_assets = {
        asset.id for _, _, asset in rows if asset and asset.provider == PERSONA_PROVIDER
    }
    links = (
        (
            await session.execute(
                select(
                    AccountPersonaPhoto.account_id,
                    AccountPersonaPhoto.media_asset_id,
                    AccountPersonaPhoto.kind,
                )
            )
        )
        .tuples()
        .all()
    )
    own_photos = {(owner, asset) for owner, asset, _ in links}
    kinds: dict[UUID, set[str]] = defaultdict(set)
    for owner, _, kind in links:
        kinds[owner].add(kind)
    persona_rows = [
        row for row, community in intended_rows if places.get(community.id, UNPLACED).persona
    ]
    persona_ids = {row.id for row in persona_rows}
    for row, _ in intended_rows:
        account = allocation.get(row.id)
        if (
            account
            and row.media_asset_id
            and (row.id in persona_ids or row.media_asset_id in personal_assets)
            and (account, row.media_asset_id) not in own_photos
        ):
            failures[row.id] = "persona_photo_mismatch"
    # Every girl sending dating/selfie publics needs at least one selfie and one other photo.
    incomplete = {
        account
        for row in persona_rows
        if (account := allocation.get(row.id)) and not set(PERSONA_KINDS) <= kinds[account]
    }
    capacity_missing = sum(reason == "account_capacity_exhausted" for reason in failures.values())
    unplaced = {
        places.get(community.id, UNPLACED).category
        for row, community in intended_rows
        if failures.get(row.id) == CATEGORY_UNASSIGNED
    }
    incompatible += sum(reason == "account_gender_mismatch" for reason in failures.values())
    reviews = (
        await session.scalars(
            select(PhotoSelectionSession)
            .where(PhotoSelectionSession.campaign_id == campaign_id)
            .order_by(PhotoSelectionSession.created_at.desc(), PhotoSelectionSession.id.desc())
        )
    ).all()
    latest: dict[UUID, PhotoSelectionSession] = {}
    for review in reviews:
        latest.setdefault(review.submission_id, review)
    review_pending = (
        sum(row.id not in latest or latest[row.id].confirmed_at is None for row, _ in intended_rows)
        if campaign.photo_review_mode == "REVIEW_BEFORE_SEND"
        else 0
    )
    ready = (
        not campaign.is_dry_run
        and campaign.status == CampaignStatus.ready
        and campaign.preparation_state in {"legacy", "ready"}
        and bool(usable)
        and campaign.track_owner_id is not None
        and bool(campaign.track_audio_id)
        and bool(intended_rows)
        and not invalid
        and not failures
        and not incomplete
        and (max_submissions is not None or not persona_media_missing)
        and not review_pending
        and all(
            (
                row.status == SubmissionStatus.pending
                or (
                    row.status == SubmissionStatus.skipped and reason == CAMPAIGN_COMMUNITY_EXCLUDED
                )
            )
            and row.vk_send_phase in {None, "queued"}
            and row.vk_send_receipt_post_id is None
            for row, reason in selected
        )
    )
    return {
        "total": len(rows),
        "resolved_sendable": eligible,
        "unavailable": unavailable,
        "gender_incompatible": incompatible,
        "intended": len(intended_rows),
        "media_assigned": assigned,
        "media_missing": missing,
        "media_invalid": invalid,
        "account_usable": bool(usable),
        "accounts_ready": len(usable),
        "total_send_capacity": sum(quota for _, quota, _ in usable),
        "capacity_unassigned": capacity_missing,
        "category_unassigned": sum(reason == CATEGORY_UNASSIGNED for reason in failures.values()),
        "unassigned_categories": sorted(unplaced, key=lambda c: (c is None, c or "")),
        "persona_targets": len(persona_rows),
        "persona_account_missing": sum(
            reason == PERSONA_ACCOUNT_MISSING for reason in failures.values()
        ),
        "persona_photo_mismatch": sum(
            reason == "persona_photo_mismatch" for reason in failures.values()
        ),
        "persona_photos_incomplete": len(incomplete),
        "persona_media_missing": persona_media_missing,
        "review_pending": review_pending,
        "assigned_per_account": [
            {
                "account_id": str(a.id),
                "name": a.name,
                "assigned": sum(v == a.id for v in allocation.values()),
                "quota": quota,
                "persona": a.id in girls,
            }
            for a, quota, _ in usable
        ],
        "ready": bool(ready),
        "_assignments": allocation,
    }, selected


async def start_campaign(
    session: AsyncSession,
    campaign_id: UUID,
    account_id: UUID | None,
    max_submissions: int | None,
    storage: MediaStorage,
    settings: Settings,
    *,
    account_ids: list[UUID] | None = None,
) -> Campaign:
    campaign = await locked_campaign(session, campaign_id)
    if campaign.is_dry_run:
        raise ConflictError("Dry-run campaigns cannot be sent")
    report, rows = await preflight(
        session,
        campaign_id,
        account_id,
        max_submissions,
        storage,
        settings,
        account_ids=account_ids,
    )
    if not report["ready"]:
        raise ConflictError(
            "Campaign preflight failed: check account, lifecycle, audio, local media and "
            "grid category distribution"
        )
    allocations = cast(dict[UUID, UUID], report["_assignments"])
    # Check the whole intended scope before queuing anything. A stale deployment
    # allowlist must not consume per-submission attempts partway through a campaign.
    allowlist = settings.vk_test_allowed_community_ids
    if allowlist:
        targets = await session.scalars(
            select(Community.vk_group_id)
            .join(Submission, Submission.community_id == Community.id)
            .where(Submission.id.in_(allocations))
        )
        outside = sum(group_id not in allowlist for group_id in targets)
        if outside:
            logger.warning(
                "campaign.start.scope_blocked",
                extra={"campaign_id": str(campaign_id), "excluded_count": outside},
            )
            raise ConflictError(f"Configured sending scope excludes {outside} campaign communities")
    # Accounts in their send sequence; allocation insertion order is the send order.
    selected_ids = list(dict.fromkeys(allocations.values()))
    send_order = {row_id: position for position, row_id in enumerate(allocations)}
    await save_pool(
        session,
        campaign_id,
        account_ids or ([account_id] if account_id else selected_ids),
        settings,
    )
    for membership in (
        await session.scalars(
            select(CampaignAccount).where(CampaignAccount.campaign_id == campaign_id)
        )
    ).all():
        membership.assigned_count = sum(
            aid == membership.account_id for aid in allocations.values()
        )
    campaign.account_id = account_id or (selected_ids[0] if selected_ids else None)
    campaign.status = CampaignStatus.running
    campaign.started_at = utcnow()
    for row, reason in rows:
        row.account_id = allocations.get(row.id)
        row.send_order = send_order.get(row.id)
        if reason:
            row.status = SubmissionStatus.skipped
            if reason != CAMPAIGN_COMMUNITY_EXCLUDED:
                row.error_code = reason
                row.error_message = "Submission excluded from sending scope"
        else:
            row.vk_send_guid = row.id
            row.vk_send_phase = "queued"
    await session.flush()
    return campaign


async def cancel_campaign(session: AsyncSession, campaign_id: UUID) -> Campaign:
    campaign = await locked_campaign(session, campaign_id)
    if campaign.status not in {
        CampaignStatus.ready,
        CampaignStatus.running,
        CampaignStatus.monitoring,
    }:
        raise ConflictError("Campaign cannot be cancelled in its current status")
    campaign.status = CampaignStatus.cancelled
    campaign.completed_at = utcnow()
    return campaign


async def autostart(
    sessions: async_sessionmaker[AsyncSession],
    storage: MediaStorage,
    settings: Settings,
    checked: dict[UUID, datetime],
) -> int:
    """Start campaigns prepared with «предложить посты» as soon as their photos are ready."""
    now = utcnow()
    query = select(Campaign.id).where(
        Campaign.auto_send.is_(True),
        Campaign.is_dry_run.is_(False),
        Campaign.deleted_at.is_(None),
        Campaign.status == CampaignStatus.ready,
        Campaign.preparation_state == "ready",
    )
    if settings.vk_sender_campaign_id is not None:
        query = query.where(Campaign.id == settings.vk_sender_campaign_id)
    async with sessions() as session:
        waiting = (await session.scalars(query.order_by(Campaign.created_at, Campaign.id))).all()
    started = 0
    for campaign_id in waiting:
        if campaign_id in checked and now - checked[campaign_id] < AUTOSTART_RECHECK:
            continue
        checked[campaign_id] = now
        try:
            async with sessions() as session, session.begin():
                campaign = await locked_campaign(session, campaign_id)
                if not (
                    campaign.auto_send
                    and campaign.status == CampaignStatus.ready
                    and campaign.preparation_state == "ready"
                ):
                    continue
                await start_campaign(session, campaign_id, None, None, storage, settings)
                started += 1
                logger.info("campaign.autostart.started", extra={"campaign_id": str(campaign_id)})
        except NotFoundError:
            continue  # deleted meanwhile
        except ConflictError:
            # Preflight is not ready yet; the campaign page shows what is missing.
            logger.info("campaign.autostart.waiting", extra={"campaign_id": str(campaign_id)})
    return started


async def refresh_campaigns(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session, session.begin():
        campaigns = (
            await session.scalars(
                select(Campaign)
                .where(Campaign.status.in_([CampaignStatus.running, CampaignStatus.monitoring]))
                .with_for_update(skip_locked=True)
            )
        ).all()
        for campaign in campaigns:
            statuses = (
                await session.scalars(
                    select(Submission.status).where(Submission.campaign_id == campaign.id)
                )
            ).all()
            if any(s in {SubmissionStatus.pending, SubmissionStatus.sending} for s in statuses):
                campaign.status = CampaignStatus.running
            elif SubmissionStatus.submitted in statuses:
                campaign.status = CampaignStatus.monitoring
            else:
                successful = any(
                    s in {SubmissionStatus.published, SubmissionStatus.not_found} for s in statuses
                )
                campaign.status = CampaignStatus.completed if successful else CampaignStatus.failed
                campaign.completed_at = utcnow()


class CampaignSender:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        client: VKClient,
        tokens: TokenProvider,
        storage: MediaStorage,
        uploader: WallPhotoUploader,
    ) -> None:
        self.sessions, self.client, self.tokens = sessions, client, tokens
        self.storage, self.uploader = storage, uploader

    @asynccontextmanager
    async def _claimed(self, submission_id: UUID | None) -> AsyncIterator[Submission | None]:
        # Campaign/account session locks fence live uploads after a DB lease expires.
        # The dedicated autocommit connection never holds a transaction over VK HTTP.
        engine = cast(AsyncEngine, self.sessions.kw["bind"])
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            try:
                yield await self._claim(submission_id, connection)
            finally:
                try:
                    await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                except BaseException:
                    # Never return a connection carrying a session lock to the pool.
                    await connection.invalidate()
                    raise

    async def _claim(
        self, submission_id: UUID | None, connection: AsyncConnection
    ) -> Submission | None:
        now = utcnow()
        settings = self.client.settings
        earlier = aliased(Submission)
        last_started = (
            select(
                Submission.campaign_id,
                func.max(Submission.vk_send_started_at).label("started_at"),
            )
            .group_by(Submission.campaign_id)
            .subquery()
        )
        async with self.sessions() as session, session.begin():
            query = (
                select(Submission)
                .join(Campaign)
                .outerjoin(Account, Submission.account_id == Account.id)
                .outerjoin(last_started, last_started.c.campaign_id == Submission.campaign_id)
                .where(
                    Campaign.is_dry_run.is_(False),
                    Submission.vk_send_readback_attempts < MAX_READBACK_ATTEMPTS,
                    or_(
                        Submission.vk_send_phase != "wall_post_started",
                        Submission.error_code.is_(None),
                    ),
                    or_(
                        Submission.vk_send_phase.in_(READBACK | {"wall_post_started"}),
                        and_(
                            literal(settings.vk_write_enabled),
                            or_(Account.vk_next_send_at.is_(None), Account.vk_next_send_at <= now),
                        ),
                    ),
                    Submission.status.in_([SubmissionStatus.pending, SubmissionStatus.sending]),
                    Submission.vk_send_phase.is_not(None),
                    or_(
                        Submission.vk_send_lease_until.is_(None),
                        Submission.vk_send_lease_until <= now,
                    ),
                    or_(Submission.vk_send_next_at.is_(None), Submission.vk_send_next_at <= now),
                    or_(
                        Campaign.status == CampaignStatus.running,
                        Submission.vk_send_phase.in_(READBACK),
                    ),
                    # One account at a time: the next account of a campaign starts only
                    # when earlier ones have no upload work left. Recovery is never held.
                    or_(
                        Submission.vk_send_phase.not_in(PRE_WALL),
                        ~exists().where(
                            earlier.campaign_id == Submission.campaign_id,
                            earlier.send_order < Submission.send_order,
                            earlier.account_id.is_distinct_from(Submission.account_id),
                            earlier.status.in_(
                                [SubmissionStatus.pending, SubmissionStatus.sending]
                            ),
                            earlier.vk_send_phase.in_(PRE_WALL),
                        ),
                    ),
                )
                .order_by(
                    last_started.c.started_at.asc().nulls_first(),
                    Submission.send_order.asc().nulls_last(),
                    Submission.created_at,
                    Submission.id,
                )
                .with_for_update(of=Submission, skip_locked=True)
            )
            if settings.vk_sender_campaign_id is not None:
                query = query.where(Submission.campaign_id == settings.vk_sender_campaign_id)
            if settings.vk_test_allowed_community_ids:
                query = query.join(Community, Submission.community_id == Community.id).where(
                    or_(
                        Submission.vk_send_phase.not_in(PRE_WALL),
                        Community.vk_group_id.in_(settings.vk_test_allowed_community_ids),
                    )
                )
            if submission_id:
                query = query.where(Submission.id == submission_id)
            # Defer a busy campaign for this tick so its queue cannot fill the scan.
            skipped: set[UUID] = set()
            handled: set[UUID] = set()
            for _ in range(20):
                row = await session.scalar(
                    query.where(
                        Submission.campaign_id.not_in(skipped), Submission.id.not_in(handled)
                    ).limit(1)
                )
                if row is None:
                    return None
                community = await session.get(Community, row.community_id)
                if not await self._lock_send(
                    connection, row, community.vk_group_id if community else None
                ):
                    skipped.add(row.campaign_id)
                    continue
                handled.add(row.id)
                if row.vk_send_phase == "wall_post_started":
                    row.error_code = "wall_post_outcome_unknown"
                    row.error_message = (
                        "Write outcome unknown; manual read-only reconciliation required"
                    )
                    row.vk_send_next_at = None
                    await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                    continue
                if row.vk_send_phase in PRE_WALL:
                    account = await session.get(Account, row.account_id)
                    if account and account.vk_next_send_at and account.vk_next_send_at > now:
                        await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                        continue
                    if row.attempt_count >= MAX_UPLOAD_ATTEMPTS:
                        row.status = SubmissionStatus.failed
                        row.error_code = "photo_upload_attempts_exhausted"
                        row.error_message = "Photo upload attempt limit reached"
                        await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                        continue
                    row.attempt_count += 1
                    row.vk_send_phase = "claimed"
                    if account:
                        account.vk_next_send_at = now + timedelta(
                            seconds=settings.vk_send_interval_seconds
                        )
                elif row.vk_send_phase not in READBACK:
                    await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                    continue
                row.status = SubmissionStatus.sending
                row.vk_send_guid = row.vk_send_guid or row.id
                row.vk_send_lease_token, row.vk_send_lease_until = uuid4(), now + LEASE
                row.vk_send_started_at = row.vk_send_started_at or now
                return row
        return None

    async def _lock_send(
        self, connection: AsyncConnection, row: Submission, group_id: int | None
    ) -> bool:
        keys = [f"dropgrid:send:campaign:{row.campaign_id}"]
        if row.account_id is not None:
            keys.append(f"dropgrid:send:account:{row.account_id}")
        if group_id is not None:
            keys.append(f"dropgrid:send:community:{group_id}")
        for key in keys:
            acquired = await connection.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), {"key": key}
            )
            if not acquired:
                await connection.execute(text("SELECT pg_advisory_unlock_all()"))
                return False
        return True

    async def _save(self, claim: Submission, **changes: object) -> bool:
        async with self.sessions() as session, session.begin():
            row = await session.scalar(
                select(Submission)
                .where(
                    Submission.id == claim.id,
                    Submission.vk_send_lease_token == claim.vk_send_lease_token,
                    Submission.vk_send_lease_until > utcnow(),
                )
                .with_for_update()
            )
            if row is None:
                return False
            for key, value in changes.items():
                setattr(row, key, value)
            return True

    async def _wall_boundary(self, claim: Submission) -> bool:
        async with self.sessions() as session, session.begin():
            # Same lock as cancel/start: cancellation linearizes before this boundary.
            campaign = await locked_campaign(session, claim.campaign_id)
            row = await session.scalar(
                select(Submission)
                .where(
                    Submission.id == claim.id,
                    Submission.vk_send_lease_token == claim.vk_send_lease_token,
                    Submission.vk_send_lease_until > utcnow(),
                    Submission.vk_send_phase == "photo_uploaded",
                )
                .with_for_update()
            )
            if row is None or campaign.status != CampaignStatus.running:
                return False
            account = await session.get(Account, row.account_id)
            community = await session.get(Community, row.community_id)
            if (
                account is None
                or not usable_account(account)
                or community is None
                or exclusion(community, account)
            ):
                return False
            self._write_gate(community.vk_group_id)
            row.vk_send_phase = "wall_post_started"
            return True

    def _write_gate(self, group_id: int | None) -> None:
        self.client.require_write("wall.post")
        allowlist = self.client.settings.vk_test_allowed_community_ids
        if group_id is None or (allowlist and group_id not in allowlist):
            raise VKWriteDisabledError("wall.post", "Target is outside configured sending scope")

    async def _readback(
        self, claim: Submission, campaign: Campaign, community: Community, account: Account
    ) -> None:
        assert account.id and community.vk_group_id and claim.vk_send_receipt_post_id is not None
        token = await self.tokens.get_token(account.id)
        posts = await self.client.get_wall_post_by_id(
            -community.vk_group_id,
            claim.vk_send_receipt_post_id,
            access_token=token,
            account_id=account.id,
        )
        matching = [p for p in posts.items if p.id == claim.vk_send_receipt_post_id]
        if len(matching) != 1:
            raise VKProtocolError("wall.getById", "Suggestion not yet visible")
        post = matching[0]
        anchor = verify_suggestion_receipt(claim, campaign, community, account, post)
        async with self.sessions() as session, session.begin():
            row = await session.scalar(
                select(Submission)
                .where(
                    Submission.id == claim.id,
                    Submission.vk_send_lease_token == claim.vk_send_lease_token,
                    Submission.vk_send_lease_until > utcnow(),
                )
                .with_for_update()
            )
            if row is None:
                return
            if anchor and campaign.vk_audio_fingerprint is None:
                locked = await session.get(Campaign, campaign.id, with_for_update=True)
                if locked and locked.vk_audio_fingerprint is None:
                    locked.vk_audio_fingerprint = anchor
            await record_suggested_submission(
                session,
                row,
                account_id=account.id,
                receipt=WallPostReceipt(post_id=claim.vk_send_receipt_post_id),
                suggestion=post,
            )
            row.vk_send_phase = "verified"
            row.vk_send_lease_token = row.vk_send_lease_until = None
            row.error_code = row.error_message = None

    async def _withdraw_stale(
        self, community: Community, account: Account, token: SecretStr
    ) -> None:
        """Delete this account's suggestions here that stayed unpublished too long.

        Best effort before every new suggestion: a failed cleanup never blocks sending.
        Only posts VK still reports as this account's pending suggestions are deleted.
        """
        assert community.vk_group_id is not None
        group_id = community.vk_group_id
        cutoff = utcnow() - timedelta(days=self.client.settings.vk_stale_suggestion_days)
        try:
            posts = await self.client.get_own_suggestions(
                group_id, access_token=token, account_id=account.id
            )
        except VKError as error:
            logger.warning("Stale suggestion lookup failed", extra={"error_code": error.code})
            return
        assert account.vk_user_id is not None
        stale = stale_suggestions(posts, group_id, account.vk_user_id, cutoff)
        if not stale:
            return
        post_ids = [post.id for post in stale]
        async with self.sessions() as session:
            tracked = await session.execute(
                select(Submission.vk_suggested_post_id, Submission.vk_send_receipt_post_id)
                .join(Campaign)
                .where(
                    Submission.community_id == community.id,
                    Submission.account_id == account.id,
                    Campaign.deleted_at.is_(None),
                    Campaign.status.in_([CampaignStatus.running, CampaignStatus.monitoring]),
                    or_(
                        Submission.vk_suggested_post_id.in_(post_ids),
                        Submission.vk_send_receipt_post_id.in_(post_ids),
                    ),
                )
            )
            protected = {post_id for row in tracked for post_id in row if post_id is not None}
        for post in stale:
            if post.id in protected:
                continue
            try:
                self._write_gate(group_id)
                await self.client.delete_wall_post(
                    -group_id, post.id, access_token=token, account_id=account.id
                )
            except VKError as error:
                logger.warning("Stale suggestion deletion failed", extra={"error_code": error.code})
                continue
            await record_withdrawn(self.sessions, community.id, account.id, post.id)

    async def _ensure_suggestion_access(
        self, community: Community, account: Account, token: SecretStr
    ) -> None:
        assert community.vk_group_id is not None
        group_id = community.vk_group_id
        access = await self.client.suggestion_access(
            group_id, access_token=token, account_id=account.id
        )
        if access.deactivated or access.is_closed:
            raise VKPermissionError("groups.getById", "Community is not public and active")
        if access.can_suggest == 0 and access.is_member == 0:
            self._write_gate(group_id)
            await self.client.join_community(group_id, access_token=token, account_id=account.id)
            access = await self.client.suggestion_access(
                group_id, access_token=token, account_id=account.id
            )
            if (
                access.deactivated
                or access.is_closed
                or access.is_member != 1
                or access.can_suggest != 1
            ):
                raise VKPermissionError(
                    "groups.join", "Suggestion access unavailable after joining"
                )
        elif access.can_suggest == 0:
            raise VKPermissionError("groups.getById", "Suggestion access unavailable")

    async def _media_for_send(
        self, claim: Submission, community: Community, asset: MediaAsset, account: Account
    ) -> tuple[MediaAsset, bytes] | None:
        # The sender holds the community lock from claim through the durable VK receipt.
        # Receipts and unknown wall writes protect the photo even before read-back.
        now = utcnow()
        cutoff = now - timedelta(days=COMMUNITY_COOLDOWN_DAYS)
        async with self.sessions() as session:
            usage = await community_usage(session, community.id, now)
            used_assets = (
                await session.scalars(
                    select(MediaAsset)
                    .join(Submission, Submission.media_asset_id == MediaAsset.id)
                    .join(Community, Community.id == Submission.community_id)
                    .where(
                        Community.vk_group_id == community.vk_group_id,
                        Submission.id != claim.id,
                        or_(
                            Submission.published_at > cutoff,
                            and_(
                                func.coalesce(Submission.vk_send_started_at, Submission.created_at)
                                > cutoff,
                                or_(
                                    Submission.vk_send_receipt_post_id.is_not(None),
                                    Submission.status.in_(
                                        (SubmissionStatus.submitted, SubmissionStatus.published)
                                    ),
                                    and_(
                                        Submission.vk_send_phase == "wall_post_started",
                                        Submission.status == SubmissionStatus.sending,
                                    ),
                                ),
                            ),
                        ),
                    )
                    .distinct()
                )
            ).all()

            duplicate = Deduplicator()

            def conflicts(photo: MediaAsset) -> bool:
                return recently_used(
                    usage,
                    photo.provider or "library",
                    photo.provider_asset_id or str(photo.id),
                    photo.sha256,
                    photo.perceptual_hash,
                    now,
                    photo.id,
                ) or any(
                    previous.id == photo.id
                    or (bool(photo.sha256) and previous.sha256 == photo.sha256)
                    or (
                        bool(photo.provider_asset_id)
                        and photo.provider == previous.provider
                        and photo.provider_asset_id == previous.provider_asset_id
                    )
                    or duplicate.near(previous.perceptual_hash, photo.perceptual_hash)
                    for previous in used_assets
                )

            max_bytes = self.client.settings.vk_max_photo_bytes
            if not conflicts(asset):
                return asset, await asyncio.to_thread(checked_media, asset, self.storage, max_bytes)

            selection_id = await session.scalar(
                select(PhotoSelectionSession.id)
                .where(PhotoSelectionSession.submission_id == claim.id)
                .order_by(PhotoSelectionSession.created_at.desc(), PhotoSelectionSession.id.desc())
                .limit(1)
            )
            if selection_id is None:
                return None

            candidates = (
                await session.execute(
                    select(PhotoSelectionCandidate.provider, MediaAsset)
                    .join(MediaAsset, MediaAsset.id == PhotoSelectionCandidate.media_asset_id)
                    .where(
                        PhotoSelectionCandidate.selection_session_id == selection_id,
                        PhotoSelectionCandidate.operator_rating.is_distinct_from("dislike"),
                        MediaAsset.enabled.is_(True),
                    )
                    .order_by(PhotoSelectionCandidate.rank)
                )
            ).all()
            persona = None
            if asset.provider == PERSONA_PROVIDER:
                persona = await session.scalar(
                    select(AccountPersonaPhoto.kind).where(
                        AccountPersonaPhoto.account_id == account.id,
                        AccountPersonaPhoto.media_asset_id == asset.id,
                    )
                )
            for provider, alternative in candidates:
                if conflicts(alternative):
                    continue
                if asset.provider == PERSONA_PROVIDER:
                    if persona is None or alternative.provider != PERSONA_PROVIDER:
                        continue
                    allowed = await session.get(AccountPersonaPhoto, (account.id, alternative.id))
                    if allowed is None or allowed.kind != persona:
                        continue
                elif alternative.provider == PERSONA_PROVIDER:
                    continue
                try:
                    data = await asyncio.to_thread(
                        checked_media, alternative, self.storage, max_bytes
                    )
                except VKInputError:
                    continue
                if not await self._save(
                    claim,
                    media_asset_id=alternative.id,
                    photo_source=provider,
                    vk_photo_upload_owner_id=None,
                    vk_photo_upload_id=None,
                ):
                    return None
                claim.media_asset_id = alternative.id
                logger.info(
                    "Replaced previously sent community photo",
                    extra={"submission_id": str(claim.id), "campaign_id": str(claim.campaign_id)},
                )
                return alternative, data
            return None

    async def _process(self, claim: Submission) -> None:
        async with self.sessions() as session:
            campaign = await get_entity(session, Campaign, claim.campaign_id)
            community = await get_entity(session, Community, claim.community_id)
            if claim.account_id is None:
                await self._save(
                    claim, status=SubmissionStatus.failed, error_code="account_missing"
                )
                return
            account = await get_entity(session, Account, claim.account_id)
            asset = (
                await session.get(MediaAsset, claim.media_asset_id)
                if claim.media_asset_id
                else None
            )
            owner = (
                await session.scalar(
                    select(AccountPersonaPhoto.account_id).where(
                        AccountPersonaPhoto.media_asset_id == asset.id
                    )
                )
                if asset and asset.provider == PERSONA_PROVIDER
                else None
            )
            # A girl's photo is never sent with another account's token.
            foreign = bool(asset and asset.provider == PERSONA_PROVIDER and owner != account.id)
        phase = claim.vk_send_phase
        try:
            if phase in READBACK:
                await self._readback(claim, campaign, community, account)
                return
            if campaign.status != CampaignStatus.running:
                await self._save(
                    claim, status=SubmissionStatus.skipped, error_code="campaign_cancelled"
                )
                return
            if not usable_account(account):
                raise VKInputError("credentials", "Account unavailable")
            reason = "persona_photo_mismatch" if foreign else exclusion(community, account)
            if reason:
                await self._save(
                    claim,
                    status=SubmissionStatus.skipped,
                    error_code=reason,
                    error_message="Community excluded from sending",
                )
                return
            if (
                asset is None
                or not asset.enabled
                or campaign.track_owner_id is None
                or not campaign.track_audio_id
            ):
                raise VKInputError("media.asset", "Prepared media and audio required")
            self._write_gate(community.vk_group_id)
            chosen = await self._media_for_send(claim, community, asset, account)
            if chosen is None:
                await self._save(
                    claim,
                    status=SubmissionStatus.skipped,
                    error_code="photo_overlap_no_alternative",
                    error_message="Photo already sent to this community; no usable alternative",
                )
                return
            asset, data = chosen
            token = await self.tokens.get_token(account.id)
            assert community.vk_group_id is not None
            await self._ensure_suggestion_access(community, account, token)
            await self._withdraw_stale(community, account, token)
            photo = await self.uploader.upload(
                data,
                community_id=community.vk_group_id,
                account_id=account.id,
                access_token=token,
                mime_type=asset.mime_type,
            )
            if not await self._save(
                claim,
                vk_send_phase="photo_uploaded",
                vk_photo_upload_owner_id=photo.owner_id,
                vk_photo_upload_id=photo.media_id,
            ):
                return
            claim.vk_photo_upload_owner_id, claim.vk_photo_upload_id = (
                photo.owner_id,
                photo.media_id,
            )
            payload = build_suggested_post_request(
                community.vk_group_id,
                caption=campaign.caption,
                photo=photo,
                audio=VKAttachment("audio", campaign.track_owner_id, campaign.track_audio_id),
            )
            payload["guid"] = str(claim.vk_send_guid)
            if not await self._wall_boundary(claim):
                await self._save(
                    claim,
                    status=SubmissionStatus.skipped,
                    error_code="send_precondition_changed",
                    error_message="Sending cancelled or preconditions changed",
                )
                return
            phase = "wall_post_started"
            receipt = await self.client.create_wall_post(
                payload, access_token=token, account_id=account.id
            )
            if not await self._save(
                claim, vk_send_receipt_post_id=receipt.post_id, vk_send_phase="receipt_received"
            ):
                return
            phase = "receipt_received"
            claim.vk_send_receipt_post_id = receipt.post_id
            await self._readback(claim, campaign, community, account)
        except VKError as error:
            if phase in READBACK:
                attempts = claim.vk_send_readback_attempts + 1
                await self._save(
                    claim,
                    vk_send_phase="readback_pending",
                    vk_send_readback_attempts=attempts,
                    error_code=(
                        "suggestion_readback_pending"
                        if attempts < MAX_READBACK_ATTEMPTS
                        else "suggestion_readback_exhausted"
                    ),
                    error_message="Receipt saved; read-only verification pending",
                    vk_send_next_at=utcnow()
                    + timedelta(seconds=min(3600, 30 * 2 ** min(attempts, 7)))
                    if attempts < MAX_READBACK_ATTEMPTS
                    else None,
                    vk_send_lease_token=None,
                    vk_send_lease_until=None,
                )
            elif phase == "wall_post_started":
                known_rejection = isinstance(error, VKAPIError)
                await self._save(
                    claim,
                    status=SubmissionStatus.failed if known_rejection else SubmissionStatus.sending,
                    error_code=f"vk_rejected_{error.code}"
                    if known_rejection
                    else "wall_post_outcome_unknown",
                    error_message="VK rejected the suggestion"
                    if known_rejection
                    else "Write outcome unknown; do not resend",
                    vk_send_next_at=None,
                    vk_send_lease_token=None,
                    vk_send_lease_until=None,
                )
            else:
                delayed_upload_retry = isinstance(error, VKUploadResponseError) or (
                    isinstance(error, (VKTransportError, VKRateLimitError))
                    and error.method == "photo.upload"
                )
                retry = (
                    (
                        isinstance(error, (VKTransportError, VKRateLimitError))
                        or delayed_upload_retry
                    )
                    and error.method != "groups.join"
                    and claim.attempt_count < MAX_UPLOAD_ATTEMPTS
                )
                retry_seconds = (
                    UPLOAD_RETRY_BASE_SECONDS * 2 ** (claim.attempt_count - 1)
                    if delayed_upload_retry
                    else 60 * claim.attempt_count
                )
                code = (
                    "photo_upload_retry"
                    if retry
                    else "photo_upload_invalid_response"
                    if isinstance(error, VKUploadResponseError)
                    else (
                        f"vk_error_{error.code}"
                        if error.code is not None
                        else "send_preflight_failed"
                    )
                )
                if isinstance(error, VKPermissionError) and error.method in {
                    "groups.getById",
                    "groups.join",
                }:
                    code = "suggestion_access_denied"
                elif error.method == "groups.join":
                    code = "community_join_failed"
                await self._save(
                    claim,
                    status=SubmissionStatus.pending if retry else SubmissionStatus.failed,
                    vk_send_phase="queued",
                    error_code=code,
                    error_message="Sending precondition or photo upload failed",
                    vk_send_next_at=utcnow() + timedelta(seconds=retry_seconds) if retry else None,
                    vk_send_lease_token=None,
                    vk_send_lease_until=None,
                )

    async def tick(self, submission_id: UUID | None = None) -> bool:
        try:
            async with self._claimed(submission_id) as claim:
                if claim is None:
                    return False
                await self._process(claim)
                return True
        finally:
            await refresh_campaigns(self.sessions)
