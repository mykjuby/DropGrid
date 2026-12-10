from copy import deepcopy

import pytest

from dropgrid.db.models import Account, Campaign, Community, Submission
from dropgrid.integrations.vk.errors import VKProtocolError
from dropgrid.integrations.vk.models import WallPostDetails
from dropgrid.services.vk_audio_identity import recording_fingerprint, verify_suggestion_receipt

AUDIO = {
    "owner_id": 100,
    "id": 200,
    "track_id": 300,
    "file_id": "recording-file",
    "release_audio_id": "release-1",
    "artist": "Artist",
    "title": "Song",
    "duration": 111,
}


def context():
    row = Submission(vk_send_receipt_post_id=42)
    campaign = Campaign(track_owner_id=100, track_audio_id=200, vk_audio_fingerprint=None)
    community = Community(vk_group_id=123)
    account = Account(vk_user_id=456)
    post = {
        "id": 42,
        "owner_id": -123,
        "from_id": 456,
        "post_type": "suggest",
        "date": 1796908885,
        "attachments": [
            {"type": "photo", "photo": {"owner_id": -123, "id": 789}},
            {"type": "audio", "audio": deepcopy(AUDIO)},
        ],
    }
    return row, campaign, community, account, post


def test_exact_id_pins_only_safe_recording_identifiers():
    row, campaign, community, account, post = context()
    post["attachments"][1]["audio"].update(url="private-url", access_key="private-key")
    anchor = verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))
    assert set(anchor) == {"owner_id", "audio_id", "track_id", "file_sha256", "release_sha256"}
    assert "private" not in str(anchor) and "recording-file" not in str(anchor)


def test_vk_audio_copy_matches_recording_not_owner_ids():
    row, campaign, community, account, post = context()
    campaign.vk_audio_fingerprint = verify_suggestion_receipt(
        row, campaign, community, account, WallPostDetails(**post)
    )
    post["attachments"][1]["audio"].update(owner_id=999, id=888, artist="ignored display spelling")
    assert (
        verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))
        is None
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("track_id", 301),
        ("file_id", "different-file"),
        ("release_audio_id", "different-release"),
        ("track_id", None),
        ("file_id", ""),
        ("release_audio_id", None),
        ("track_id", True),
    ],
)
def test_metadata_alone_never_confirms_an_audio_copy(field, value):
    row, campaign, community, account, post = context()
    campaign.vk_audio_fingerprint = verify_suggestion_receipt(
        row, campaign, community, account, WallPostDetails(**post)
    )
    post["attachments"][1]["audio"].update(owner_id=999, id=888)
    post["attachments"][1]["audio"][field] = value
    with pytest.raises(VKProtocolError):
        verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))


@pytest.mark.parametrize("changed", [True, False])
def test_no_unanchored_or_stale_recording_match(changed):
    row, campaign, community, account, post = context()
    if changed:
        campaign.vk_audio_fingerprint = verify_suggestion_receipt(
            row, campaign, community, account, WallPostDetails(**post)
        )
        campaign.track_audio_id = 201
    post["attachments"][1]["audio"].update(owner_id=999, id=888)
    with pytest.raises(VKProtocolError):
        verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))


@pytest.mark.parametrize(
    "field,value",
    [("id", 43), ("owner_id", -124), ("from_id", 457), ("post_type", "post"), ("date", None)],
)
def test_recording_match_cannot_override_receipt_identity(field, value):
    row, campaign, community, account, post = context()
    campaign.vk_audio_fingerprint = verify_suggestion_receipt(
        row, campaign, community, account, WallPostDetails(**post)
    )
    post[field] = value
    with pytest.raises(VKProtocolError):
        verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))


@pytest.mark.parametrize("kind", ["photo", "audio"])
def test_missing_or_duplicate_media_cannot_be_confirmed(kind):
    row, campaign, community, account, post = context()
    post["attachments"] = [a for a in post["attachments"] if a["type"] != kind]
    with pytest.raises(VKProtocolError):
        verify_suggestion_receipt(row, campaign, community, account, WallPostDetails(**post))


def test_fingerprint_rejects_malformed_fields():
    assert recording_fingerprint({}) is None
    assert recording_fingerprint({**AUDIO, "file_id": "a" * 1025}) is None
