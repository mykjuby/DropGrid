"""Read-only VK recovery of persisted receipts. Never queues a new write."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dropgrid.db.models import Account, Campaign, Community, MediaAsset, Submission, utcnow
from dropgrid.domain.enums import SubmissionStatus
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.credentials import TokenProvider
from dropgrid.integrations.vk.errors import VKError, VKProtocolError
from dropgrid.integrations.vk.models import VKNotification, WallPostDetails, WallPostReceipt
from dropgrid.integrations.vk.read_only import preparation_read_only
from dropgrid.services.publication import (
    attachments,
    notification_mapping,
    record_suggested_submission,
    vk_date,
)
from dropgrid.services.vk_audio_identity import verify_audio_recording, verify_suggestion_receipt

Result = Literal["verified", "not_eligible", "unavailable", "needs_review", "read_error"]


async def _snapshot(
    sessions: async_sessionmaker[AsyncSession], identity: UUID
) -> tuple[Submission, Campaign, Community, Account] | None:
    async with sessions() as session:
        row = await session.get(Submission, identity)
        if row is None or row.account_id is None or not row.vk_send_receipt_post_id:
            return None
        campaign = await session.get(Campaign, row.campaign_id)
        community = await session.get(Community, row.community_id)
        account = await session.get(Account, row.account_id)
        if not campaign or not community or not account or not community.vk_group_id:
            return None
        return row, campaign, community, account


async def _post(
    client: VKClient,
    tokens: TokenProvider,
    row: Submission,
    community: Community,
    account: Account,
    post_id: int | None = None,
) -> WallPostDetails | None:
    assert community.vk_group_id and row.vk_send_receipt_post_id
    boundary = preparation_read_only.set(True)
    try:
        token = await tokens.get_token(account.id)
        posts = await client.get_wall_post_by_id(
            -community.vk_group_id,
            post_id or row.vk_send_receipt_post_id,
            access_token=token,
            account_id=account.id,
        )
        if len(posts.items) == 1:
            return posts.items[0]
        return None
    finally:
        preparation_read_only.reset(boundary)


async def pin_audio_anchor(
    sessions: async_sessionmaker[AsyncSession],
    client: VKClient,
    tokens: TokenProvider,
    submission_id: UUID,
) -> bool:
    """Bootstrap old campaigns from an already verified exact-ID suggestion only."""
    snapshot = await _snapshot(sessions, submission_id)
    if not snapshot:
        return False
    row, campaign, community, account = snapshot
    if row.status != SubmissionStatus.submitted or row.vk_send_phase != "verified":
        return False
    try:
        post = await _post(client, tokens, row, community, account)
        anchor = (
            verify_suggestion_receipt(row, campaign, community, account, post) if post else None
        )
    except VKError:
        return False
    if anchor is None:
        return False
    async with sessions() as session, session.begin():
        locked = await session.get(Campaign, campaign.id, with_for_update=True)
        if not locked or (locked.track_owner_id, locked.track_audio_id) != (
            campaign.track_owner_id,
            campaign.track_audio_id,
        ):
            return False
        if locked.vk_audio_fingerprint is not None:
            return locked.vk_audio_fingerprint == anchor
        locked.vk_audio_fingerprint = anchor
    return True


def _eligible(row: Submission) -> bool:
    return (
        row.status == SubmissionStatus.sending
        and row.vk_send_phase in {"receipt_received", "readback_pending"}
        and bool(row.vk_send_receipt_post_id)
        and (row.vk_send_lease_until is None or row.vk_send_lease_until <= utcnow())
    )


async def reconcile_receipt(
    sessions: async_sessionmaker[AsyncSession],
    client: VKClient,
    tokens: TokenProvider,
    submission_id: UUID,
) -> Result:
    snapshot = await _snapshot(sessions, submission_id)
    if not snapshot or not _eligible(snapshot[0]):
        return "not_eligible"
    row, campaign, community, account = snapshot
    try:
        post = await _post(client, tokens, row, community, account)
        if post is None or post.is_deleted:
            return "unavailable"
        verify_suggestion_receipt(row, campaign, community, account, post)
    except VKProtocolError:
        return "needs_review"
    except VKError:
        return "read_error"
    async with sessions() as session, session.begin():
        locked = await session.scalar(
            select(Submission).where(Submission.id == row.id).with_for_update()
        )
        if (
            not locked
            or not _eligible(locked)
            or (locked.account_id, locked.vk_send_receipt_post_id, locked.vk_send_guid)
            != (row.account_id, row.vk_send_receipt_post_id, row.vk_send_guid)
        ):
            return "not_eligible"
        current_campaign = await session.get(Campaign, campaign.id, with_for_update=True)
        assert current_campaign is not None
        anchor = verify_suggestion_receipt(locked, current_campaign, community, account, post)
        if anchor and current_campaign.vk_audio_fingerprint is None:
            current_campaign.vk_audio_fingerprint = anchor
        assert locked.vk_send_receipt_post_id
        await record_suggested_submission(
            session,
            locked,
            account_id=account.id,
            receipt=WallPostReceipt(post_id=locked.vk_send_receipt_post_id),
            suggestion=post,
        )
        locked.vk_send_phase = "verified"
        locked.vk_send_next_at = None
        locked.vk_send_lease_token = locked.vk_send_lease_until = None
        locked.error_code = locked.error_message = None
    return "verified"


async def reconcile_published_receipt(
    sessions: async_sessionmaker[AsyncSession],
    client: VKClient,
    tokens: TokenProvider,
    submission_id: UUID,
    event: VKNotification,
) -> Result:
    """Recover via VK's explicit old-ID -> new-ID notification plus a fresh read.

    No synthetic suggestion or submission timestamp is manufactured.
    """
    snapshot = await _snapshot(sessions, submission_id)
    if not snapshot or not _eligible(snapshot[0]):
        return "not_eligible"
    row, campaign, community, account = snapshot
    links = [
        m
        for m in notification_mapping(event)
        if m.group == community.vk_group_id and m.suggested_id == row.vk_send_receipt_post_id
    ]
    if len(links) != 1 or row.vk_send_started_at is None:
        return "needs_review"
    link = links[0]
    try:
        post = await _post(client, tokens, row, community, account, link.published_id)
        date = vk_date(post.date) if post else None
        if (
            post is None
            or post.is_deleted
            or post.id != link.published_id
            or post.owner_id != -link.group
            or post.post_type != "post"
            or attachments(post, "photo") != [link.photo]
            or date is None
            or date < row.vk_send_started_at
            or date > utcnow() + timedelta(minutes=1)
        ):
            return "needs_review"
    except VKError:
        return "needs_review"
    async with sessions() as session, session.begin():
        locked = await session.scalar(
            select(Submission).where(Submission.id == row.id).with_for_update()
        )
        if (
            not locked
            or not _eligible(locked)
            or (locked.account_id, locked.vk_send_receipt_post_id, locked.vk_send_guid)
            != (row.account_id, row.vk_send_receipt_post_id, row.vk_send_guid)
        ):
            return "not_eligible"
        current_campaign = await session.get(Campaign, campaign.id, with_for_update=True)
        assert current_campaign is not None
        # Publication identity is proved by the explicit receipt/photo mapping.
        # As in PublicationMonitor, audio is evidence, not proof of publication:
        # an admin may remove/change it after accepting the suggestion.
        try:
            verify_audio_recording(current_campaign, post)
            audio_match = True
        except VKProtocolError:
            audio_match = False
        duplicate = await session.scalar(
            select(Submission.id)
            .join(Community)
            .where(
                Submission.id != locked.id,
                Submission.account_id == account.id,
                Community.vk_group_id == link.group,
                Submission.vk_send_receipt_post_id == link.suggested_id,
            )
            .limit(1)
        )
        if duplicate:
            return "needs_review"
        locked.vk_suggested_post_id = link.suggested_id
        locked.vk_canonical_photo_owner_id, locked.vk_canonical_photo_id = link.photo
        audio = attachments(post, "audio")
        locked.vk_audio_owner_id, locked.vk_audio_id = audio[0] if len(audio) == 1 else (None, None)
        locked.vk_published_post_id = post.id
        locked.published_post_url = f"https://vk.com/wall-{link.group}_{post.id}"
        locked.published_at = date
        locked.vk_publication_detected_at = locked.vk_last_checked_at = utcnow()
        locked.vk_next_check_at = None
        locked.status = SubmissionStatus.published
        locked.vk_send_phase = "verified"
        locked.vk_send_next_at = None
        locked.vk_send_lease_token = locked.vk_send_lease_until = None
        locked.error_code = locked.error_message = None
        if not audio_match:
            locked.error_code = "published_audio_unverified"
        locked.vk_monitor_evidence = {
            "source": "wall_publish",
            "result": "verified",
            "notification_match": True,
            "notification_photo_match": True,
            "notification_community_match": True,
            "audio_match": audio_match,
        }
        if locked.media_asset_id:
            await session.execute(
                update(MediaAsset)
                .where(MediaAsset.id == locked.media_asset_id)
                .values(usage_count=MediaAsset.usage_count + 1, last_used_at=date)
            )
            from dropgrid.photos.rotation import record_media_usage

            asset = await session.get(MediaAsset, locked.media_asset_id)
            if asset:
                await record_media_usage(session, community.id, asset, locked.id, date)
    return "verified"
