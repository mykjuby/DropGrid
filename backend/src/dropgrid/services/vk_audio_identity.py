"""Recording identity observed in official VK wall responses, never URL/metadata matching."""

import hashlib
from typing import Any

from dropgrid.db.models import Account, Campaign, Community, Submission
from dropgrid.integrations.vk.errors import VKProtocolError
from dropgrid.integrations.vk.models import WallPostDetails
from dropgrid.services.publication import attachments, vk_date


def recording_fingerprint(audio: dict[str, Any]) -> dict[str, object] | None:
    track, file, release = (audio.get(k) for k in ("track_id", "file_id", "release_audio_id"))
    if (
        type(track) is not int
        or track <= 0
        or not isinstance(file, str)
        or not 1 <= len(file) <= 1024
        or not isinstance(release, str)
        or not 1 <= len(release) <= 1024
    ):
        return None
    return {
        "track_id": track,
        "file_sha256": hashlib.sha256(file.encode()).hexdigest(),
        "release_sha256": hashlib.sha256(release.encode()).hexdigest(),
    }


def verify_suggestion_receipt(
    claim: Submission,
    campaign: Campaign,
    community: Community,
    account: Account,
    post: WallPostDetails,
) -> dict[str, object] | None:
    """Return a new trusted anchor only for the exact originally requested audio ID.

    Copies must match all three pinned recording identifiers, in addition to the
    receipt, author, wall and canonical photo checks. Names/duration never qualify.
    """
    if community.vk_group_id is None:
        raise VKProtocolError("wall.getById", "Community identity missing")
    photos = attachments(post, "photo")
    if (
        post.id != claim.vk_send_receipt_post_id
        or bool(post.is_deleted)
        or post.owner_id != -community.vk_group_id
        or post.from_id != account.vk_user_id
        or post.post_type != "suggest"
        or len(photos) != 1
        or photos[0][0] != -community.vk_group_id
        or vk_date(post.date) is None
    ):
        raise VKProtocolError("wall.getById", "Suggestion identity could not be verified")
    return verify_audio_recording(campaign, post)


def verify_audio_recording(campaign: Campaign, post: WallPostDetails) -> dict[str, object] | None:
    raw = [a.get("audio") for a in post.attachments if a.get("type") == "audio"]
    if len(raw) != 1 or not isinstance(raw[0], dict) or len(attachments(post, "audio")) != 1:
        raise VKProtocolError("wall.getById", "Expected one audio attachment")
    audio = raw[0]
    fingerprint = recording_fingerprint(audio)
    expected = (campaign.track_owner_id, campaign.track_audio_id)
    if (audio.get("owner_id"), audio.get("id")) == expected:
        return (
            {"owner_id": expected[0], "audio_id": expected[1], **fingerprint}
            if fingerprint
            else None
        )
    anchor = campaign.vk_audio_fingerprint
    if (
        not fingerprint
        or not anchor
        or (anchor.get("owner_id"), anchor.get("audio_id")) != expected
        or any(anchor.get(k) != v for k, v in fingerprint.items())
    ):
        raise VKProtocolError("wall.getById", "Audio recording identity could not be verified")
    return None
