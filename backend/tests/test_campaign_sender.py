"""Real PostgreSQL leases plus mocked VK API and multipart boundaries."""

import asyncio
import hashlib
from datetime import timedelta
from io import BytesIO
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import func, select

from dropgrid.config import Settings
from dropgrid.db.models import (
    Account,
    Campaign,
    Community,
    CommunityMediaUsage,
    Grid,
    GridCategoryGender,
    GridCommunity,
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
    CategoryGender,
    GenderTag,
    SubmissionStatus,
)
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.errors import VKProtocolError, VKUploadResponseError
from dropgrid.integrations.vk.photos import WallPhotoUploader
from dropgrid.photos.images import LocalMediaStorage
from dropgrid.services.catalog import ConflictError
from dropgrid.services.sending import (
    CampaignSender,
    cancel_campaign,
    preflight,
    refresh_campaigns,
    start_campaign,
)

pytestmark = pytest.mark.integration
GROUP = 242100737
USER = 615459987


class NoWait:
    async def acquire(self, account_id):
        pass


class Tokens:
    async def get_token(self, account_id):
        return SecretStr("mock-secret-token")


class Crash(BaseException):
    pass


async def seed(sessions, tmp_path, count=1):
    output = BytesIO()
    Image.new("RGB", (800, 800), "blue").save(output, "JPEG")
    data = output.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    storage = LocalMediaStorage(tmp_path)
    key = f"{digest[:2]}/{digest}.jpg"
    path = storage.path(key)
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    async with sessions() as s, s.begin():
        account = Account(
            name="Sender",
            vk_user_id=USER,
            encrypted_access_token="mock-only",
            gender_tag=GenderTag.male,
        )
        grid = Grid(name="Pilot")
        asset = MediaAsset(
            storage_key=key, sha256=digest, width=800, height=800, mime_type="image/jpeg"
        )
        s.add_all([account, grid, asset])
        await s.flush()
        campaign = Campaign(
            name="Pilot",
            grid_id=grid.id,
            track_url="https://vk.com/audio2000410139_456245636",
            track_owner_id=2000410139,
            track_audio_id=456245636,
            status=CampaignStatus.ready,
            caption="test caption",
        )
        s.add(campaign)
        s.add(GridCategoryGender(grid_id=grid.id, category="ОБЩЕЕ", gender=CategoryGender.unisex))
        await s.flush()
        ids = []
        for i in range(count):
            community = Community(
                domain=f"target{i}", vk_group_id=GROUP + i, resolution_status="resolved"
            )
            s.add(community)
            await s.flush()
            s.add(GridCommunity(grid_id=grid.id, community_id=community.id, category="ОБЩЕЕ"))
            row = Submission(
                campaign_id=campaign.id, community_id=community.id, media_asset_id=asset.id
            )
            s.add(row)
            await s.flush()
            ids.append(row.id)
        return campaign.id, account.id, asset.id, ids, storage


async def start(sessions, seed, settings=None, limit=None):
    cid, aid, _, _, storage = seed
    async with sessions() as s, s.begin():
        return await start_campaign(
            s, cid, aid, limit, storage, settings or Settings(_env_file=None)
        )


async def get(sessions, id, model=Submission):
    async with sessions() as s:
        return await s.get(model, id)


async def due(sessions, id):
    async with sessions() as s, s.begin():
        row = await s.get(Submission, id)
        row.vk_send_lease_until = utcnow() - timedelta(seconds=1)
        row.vk_send_next_at = None
        account = await s.get(Account, row.account_id)
        account.vk_next_send_at = None


def mock(
    sessions,
    storage,
    *,
    error=None,
    empty=0,
    hook=None,
    writes=True,
    allowlist=frozenset(),
    user_owned_upload=False,
    suggestions=(),
    delete_error=None,
    upload_response=None,
    access=None,
    after_join=None,
    join_error=None,
    audio_fields=None,
):
    seen = []
    photo = {"owner_id": -GROUP, "id": 100}
    post = {
        "id": 42,
        "owner_id": -GROUP,
        "from_id": USER,
        "post_type": "suggest",
        "date": int(utcnow().timestamp()),
        "attachments": [
            {"type": "photo", "photo": photo.copy()},
            {"type": "audio", "audio": {"owner_id": 2000410139, "id": 456245636}},
        ],
    }
    post["attachments"][1]["audio"].update(audio_fields or {})
    reads = 0
    joined = False

    async def handle(request):
        nonlocal reads, joined
        method = request.url.path.rsplit("/", 1)[-1]
        params = parse_qs(request.content.decode())
        seen.append((method, params))
        if hook:
            await hook(method, params)
        if method == error:
            raise httpx.ReadTimeout("secret upstream URL", request=request)
        if method == "groups.getById":
            info = after_join if joined else access
            result = {
                "groups": [
                    {
                        "id": int(params["group_id"][0]),
                        "is_member": 0,
                        "can_suggest": 1,
                        **(info or {}),
                    }
                ]
            }
        elif method == "groups.join":
            if join_error:
                return httpx.Response(200, json={"error": {"error_code": join_error}})
            joined = True
            result = 1
        elif method == "wall.get":
            assert params["filter"] == ["suggests"]
            owner = int(params["owner_id"][0])
            items = [p for p in suggestions if p["owner_id"] == owner]
            result = {"count": len(items), "items": items}
        elif method == "wall.delete":
            if delete_error:
                return httpx.Response(200, json={"error": {"error_code": delete_error}})
            result = 1
        elif method == "photos.getWallUploadServer":
            photo["owner_id"] = USER if user_owned_upload else -int(params["group_id"][0])
            photo["id"] += 1
            result = {
                "upload_url": "https://pu.vk.com/upload?private=test",
                "album_id": 1,
                "user_id": USER,
            }
        elif method == "photos.saveWallPhoto":
            result = [photo.copy()]
        elif method == "wall.post":
            assert params["attachments"] == [
                f"photo{photo['owner_id']}_{photo['id']},audio2000410139_456245636"
            ]
            assert params["message"] == ["test caption"]
            assert "guid" in params and params["from_group"] == ["0"]
            post["owner_id"] = int(params["owner_id"][0])
            post["attachments"][0]["photo"] = (
                {"owner_id": int(params["owner_id"][0]), "id": photo["id"] + 1000}
                if user_owned_upload
                else photo.copy()
            )
            result = {"post_id": 42}
        elif method == "wall.getById":
            reads += 1
            result = {"items": [] if reads <= empty else [post]}
        else:
            pytest.fail("Unexpected VK method")
        return httpx.Response(200, json={"response": result})

    async def upload(request):
        seen.append(("multipart", {}))
        assert "multipart/form-data" in request.headers["content-type"]
        assert b"mock-secret-token" not in request.content
        response = upload_response() if callable(upload_response) else upload_response
        if isinstance(response, str):
            return httpx.Response(200, text=response)
        if response is not None:
            return httpx.Response(200, json=response)
        return httpx.Response(200, json={"server": 9, "photo": "uploaded", "hash": "private-hash"})

    client = VKClient(
        Settings(
            _env_file=None,
            vk_write_enabled=writes,
            vk_test_allowed_community_ids=allowlist,
            vk_max_attempts=1,
        ),
        transport=httpx.MockTransport(handle),
        limiter=NoWait(),
    )
    uploader = WallPhotoUploader(client, transport=httpx.MockTransport(upload))
    return CampaignSender(sessions, client, Tokens(), storage, uploader), seen, post


async def test_success_and_repeated_ticks_are_idempotent(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    cid, aid, mid, ids, storage = data
    sender, seen, _ = mock(sessions, storage)
    assert await sender.tick(ids[0])
    for _ in range(3):
        assert not await sender.tick(ids[0])
    assert [m for m, _ in seen] == [
        "groups.getById",
        "wall.get",
        "photos.getWallUploadServer",
        "multipart",
        "photos.saveWallPhoto",
        "wall.post",
        "wall.getById",
    ]
    row = await get(sessions, ids[0])
    assert row.status == SubmissionStatus.submitted and row.account_id == aid
    assert row.vk_send_phase == "verified" and row.vk_send_guid == row.id
    assert row.vk_send_receipt_post_id == row.vk_suggested_post_id == 42
    assert row.vk_canonical_photo_owner_id == -GROUP and row.vk_canonical_photo_id == 101
    assert (row.vk_audio_owner_id, row.vk_audio_id) == (2000410139, 456245636)
    assert row.submitted_at and row.vk_send_lease_token is None
    assert (await get(sessions, mid, MediaAsset)).usage_count == 1
    async with sessions() as s:
        assert await s.scalar(select(func.count()).select_from(CommunityMediaUsage)) == 1
    assert (await get(sessions, cid, Campaign)).status == CampaignStatus.monitoring


@pytest.mark.parametrize(
    "response",
    [{}, {"server": 9, "photo": "[]", "hash": "private-hash"}, "<html>private upstream</html>"],
)
async def test_invalid_upload_response_never_reaches_save_or_post(sessions, tmp_path, response):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4], upload_response=response)
    assert await sender.tick(data[3][0])
    row = await get(sessions, data[3][0])
    assert row.status == SubmissionStatus.pending
    assert row.error_code == "photo_upload_retry"
    assert utcnow() + timedelta(minutes=14) < row.vk_send_next_at
    assert row.vk_send_receipt_post_id is None and row.vk_photo_upload_id is None
    assert [method for method, _ in seen] == [
        "groups.getById",
        "wall.get",
        "photos.getWallUploadServer",
        "multipart",
    ]


async def test_upload_retry_refreshes_server_and_posts_only_once(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    responses = iter([{}, {"server": 10, "photo": "accepted", "hash": "hash"}])
    sender, seen, _ = mock(sessions, data[4], upload_response=lambda: next(responses))
    sid = data[3][0]
    assert await sender.tick(sid)
    assert not await sender.tick(sid)
    await due(sessions, sid)
    assert await sender.tick(sid)
    row = await get(sessions, sid)
    assert row.status == SubmissionStatus.submitted and row.attempt_count == 2
    assert row.error_code is None
    methods = [method for method, _ in seen]
    assert methods.count("photos.getWallUploadServer") == methods.count("multipart") == 2
    assert methods.count("photos.saveWallPhoto") == methods.count("wall.post") == 1
    assert not await sender.tick(sid)


async def test_invalid_upload_retries_are_bounded(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4], upload_response={})
    sid = data[3][0]
    for attempt in range(1, 4):
        await due(sessions, sid)
        assert await sender.tick(sid)
        row = await get(sessions, sid)
        assert row.attempt_count == attempt
        if attempt < 3:
            assert row.status == SubmissionStatus.pending
            assert row.vk_send_next_at > utcnow() + timedelta(minutes=15 * attempt - 1)
        else:
            assert row.status == SubmissionStatus.failed
            assert row.error_code == "photo_upload_invalid_response"
            assert row.vk_send_next_at is None
    assert not await sender.tick(sid)
    assert sum(method == "photos.getWallUploadServer" for method, _ in seen) == 3
    assert all(method not in {"photos.saveWallPhoto", "wall.post"} for method, _ in seen)


@pytest.mark.parametrize("code", [5, 14, 15])
async def test_declared_upload_auth_captcha_permission_errors_are_not_retried(
    sessions, tmp_path, code
):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(
        sessions, data[4], upload_response={"error": {"error_code": code, "error_msg": "secret"}}
    )
    assert await sender.tick(data[3][0])
    row = await get(sessions, data[3][0])
    assert row.status == SubmissionStatus.failed and row.error_code == f"vk_error_{code}"
    assert row.vk_send_next_at is None
    assert all(method not in {"photos.saveWallPhoto", "wall.post"} for method, _ in seen)


async def test_unsafe_upload_url_is_not_treated_as_transient(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, _, _ = mock(sessions, data[4])
    sender.uploader.upload = AsyncMock(
        side_effect=VKProtocolError("photo.upload", "Untrusted VK upload server URL")
    )
    assert await sender.tick(data[3][0])
    row = await get(sessions, data[3][0])
    assert row.status == SubmissionStatus.failed and row.vk_send_next_at is None


async def test_upload_response_error_after_wall_boundary_never_reposts(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)

    async def fail_at_wall(method, params):
        if method == "wall.post":
            raise VKUploadResponseError("invalid_fields")

    sender, seen, _ = mock(sessions, data[4], hook=fail_at_wall)
    sid = data[3][0]
    assert await sender.tick(sid)
    row = await get(sessions, sid)
    assert row.error_code == "wall_post_outcome_unknown"
    assert row.status == SubmissionStatus.sending and row.vk_send_next_at is None
    await sender.tick(sid)
    assert sum(method == "wall.post" for method, _ in seen) == 1


@pytest.mark.parametrize(
    "phase",
    ["claimed", "photo_uploaded", "wall_post_started", "receipt_received", "readback_pending"],
)
async def test_crash_phase_recovery(sessions, tmp_path, phase):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    async with sessions() as s, s.begin():
        row = await s.get(Submission, sid)
        row.status = SubmissionStatus.sending
        row.vk_send_phase = phase
        row.vk_photo_upload_owner_id, row.vk_photo_upload_id = -GROUP, 100
        if phase in {"receipt_received", "readback_pending"}:
            row.vk_send_receipt_post_id = 42
    sender, seen, _ = mock(sessions, data[4])
    await sender.tick(sid)
    methods = [m for m, _ in seen]
    row = await get(sessions, sid)
    if phase == "wall_post_started":
        assert methods == [] and row.error_code == "wall_post_outcome_unknown"
        await due(sessions, sid)
        await sender.tick(sid)
        assert seen == []
    elif phase in {"receipt_received", "readback_pending"}:
        assert methods == ["wall.getById"] and row.status == SubmissionStatus.submitted
    else:
        assert methods.count("wall.post") == 1 and methods.count("multipart") == 1
    assert row.vk_send_guid == sid


@pytest.mark.parametrize(
    "error", ["wall.post", "photos.getWallUploadServer", "photos.saveWallPhoto"]
)
async def test_transport_failure_write_boundary(sessions, tmp_path, error):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    sender, seen, _ = mock(sessions, data[4], error=error)
    for _ in range(5):
        await sender.tick(sid)
        await due(sessions, sid)
    row = await get(sessions, sid)
    calls = [m for m, _ in seen]
    if error == "wall.post":
        assert calls.count("wall.post") == 1
        assert (
            row.error_code == "wall_post_outcome_unknown" and row.status == SubmissionStatus.sending
        )
    else:
        assert calls.count(error) == 3 and "wall.post" not in calls
        assert row.status == SubmissionStatus.failed
    assert row.vk_send_guid == sid


async def test_receipt_persisted_before_delayed_readback_and_no_resend(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]

    async def hook(method, params):
        if method == "wall.getById":
            row = await get(sessions, sid)
            assert row.vk_send_receipt_post_id == 42
            assert row.vk_send_phase in {"receipt_received", "readback_pending"}

    sender, seen, _ = mock(sessions, data[4], empty=2, hook=hook)
    for _ in range(3):
        await sender.tick(sid)
        await due(sessions, sid)
    assert [m for m, _ in seen].count("wall.post") == 1
    assert [m for m, _ in seen].count("wall.getById") == 3
    assert (await get(sessions, sid)).status == SubmissionStatus.submitted
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 1


async def test_receipt_survives_actual_process_crash(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]

    async def crash(method, params):
        if method == "wall.getById":
            raise Crash

    sender, seen, _ = mock(sessions, data[4], hook=crash)
    with pytest.raises(Crash):
        await sender.tick(sid)
    assert (await get(sessions, sid)).vk_send_receipt_post_id == 42
    await due(sessions, sid)
    recovery, recovered, post = mock(sessions, data[4])
    post["attachments"][0]["photo"]["id"] = 101
    await recovery.tick(sid)
    assert [m for m, _ in recovered] == ["wall.getById"]
    assert (await get(sessions, sid)).status == SubmissionStatus.submitted


async def test_crash_immediately_before_wall_post_never_replays(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]

    async def crash(method, params):
        if method == "wall.post":
            assert (await get(sessions, sid)).vk_send_phase == "wall_post_started"
            raise Crash

    sender, seen, _ = mock(sessions, data[4], hook=crash)
    with pytest.raises(Crash):
        await sender.tick(sid)
    await due(sessions, sid)
    await sender.tick(sid)
    assert [m for m, _ in seen].count("wall.post") == 1
    assert (await get(sessions, sid)).error_code == "wall_post_outcome_unknown"


async def test_concurrent_workers_and_live_expired_lease_do_not_overlap(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(method, params):
        if method == "photos.getWallUploadServer":
            entered.set()
            await release.wait()

    first, seen, _ = mock(sessions, data[4], hook=pause)
    second, seen2, _ = mock(sessions, data[4])
    task = asyncio.create_task(first.tick(sid))
    await asyncio.wait_for(entered.wait(), 5)
    await due(sessions, sid)
    assert not await second.tick(sid)
    release.set()
    await task
    assert seen2 == [] and "wall.post" not in [m for m, _ in seen]
    # Lease fenced out after upload. Recovery safely uploads again with same GUID.
    assert await second.tick(sid)
    assert [m for m, _ in seen2].count("wall.post") == 1


async def test_campaign_workers_isolate_scope_and_share_account_lock(sessions, tmp_path):
    first_campaign, first_account, asset, (first_row,), storage = await seed(sessions, tmp_path)
    await start(sessions, (first_campaign, first_account, asset, [first_row], storage))
    async with sessions() as db, db.begin():
        original = await db.get(Campaign, first_campaign)
        original_row = await db.get(Submission, first_row)
        second = Campaign(
            name="Second campaign",
            grid_id=original.grid_id,
            track_url=original.track_url,
            track_owner_id=original.track_owner_id,
            track_audio_id=original.track_audio_id,
            status=CampaignStatus.ready,
        )
        different = Account(
            name="Second sender", vk_user_id=USER + 1, encrypted_access_token="mock-only"
        )
        db.add_all([second, different])
        await db.flush()
        second_campaign, second_account = second.id, different.id
        row = Submission(
            campaign_id=second_campaign,
            community_id=original_row.community_id,
            media_asset_id=asset,
        )
        db.add(row)
        await db.flush()
        second_row = row.id
        await start_campaign(db, second_campaign, first_account, None, storage, Settings())

    first, _, _ = mock(sessions, storage)
    second, _, _ = mock(sessions, storage)
    first.client.settings.vk_sender_campaign_id = first_campaign
    second.client.settings.vk_sender_campaign_id = second_campaign
    async with second._claimed(first_row) as outside_scope:
        assert outside_scope is None

    async with first._claimed(first_row) as claimed:
        assert claimed is not None
        # A long-running sender can outlast the pacing timer. The account lock still holds.
        await due(sessions, first_row)
        async with second._claimed(second_row) as blocked:
            assert blocked is None
        async with sessions() as db, db.begin():
            (await db.get(Submission, second_row)).account_id = second_account
        async with second._claimed(second_row) as same_wall:
            assert same_wall is None
        async with sessions() as db, db.begin():
            other_community = Community(domain="other-wall", vk_group_id=GROUP + 1)
            db.add(other_community)
            await db.flush()
            (await db.get(Submission, second_row)).community_id = other_community.id
        async with second._claimed(second_row) as parallel:
            assert parallel is not None and parallel.campaign_id == second_campaign


async def test_same_asset_is_freshly_uploaded_per_submission_and_paced(sessions, tmp_path):
    data = await seed(sessions, tmp_path, count=2)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4])
    await sender.tick(data[3][0])
    assert not await sender.tick(data[3][1])
    await due(sessions, data[3][1])
    await sender.tick(data[3][1])
    assert [m for m, _ in seen].count("wall.post") == 2
    assert [m for m, _ in seen].count("multipart") == 2
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 2
    assert (await get(sessions, data[3][0])).vk_canonical_photo_id != (
        await get(sessions, data[3][1])
    ).vk_canonical_photo_id


@pytest.mark.parametrize(
    "problem",
    [
        "unresolved",
        "unavailable",
        "gender",
        "missing_media",
        "disabled_media",
        "missing_file",
        "inactive_account",
        "missing_token",
        "wrong_lifecycle",
        "audio",
    ],
)
async def test_strict_start_preconditions(sessions, tmp_path, problem):
    data = await seed(sessions, tmp_path, count=2)
    async with sessions() as s, s.begin():
        row = await s.get(Submission, data[3][0])
        community = await s.get(Community, row.community_id)
        asset = await s.get(MediaAsset, data[2])
        account = await s.get(Account, data[1])
        campaign = await s.get(Campaign, data[0])
        if problem == "unresolved":
            community.resolution_status = "unresolved"
        if problem == "unavailable":
            community.is_active = False
        if problem == "gender":
            community.required_gender_tag = GenderTag.female
        if problem == "missing_media":
            row.media_asset_id = None
        if problem == "disabled_media":
            asset.enabled = False
        if problem == "missing_file":
            data[4].path(asset.storage_key).unlink()
        if problem == "inactive_account":
            account.status = AccountStatus.disabled
        if problem == "missing_token":
            account.encrypted_access_token = None
        if problem == "wrong_lifecycle":
            campaign.status = CampaignStatus.draft
        if problem == "audio":
            campaign.track_audio_id = None
    # A community the bot could not find a photo for is skipped like an unavailable one.
    if problem in {"unresolved", "unavailable", "gender", "missing_media"}:
        await start(sessions, data)
        row = await get(sessions, data[3][0])
        assert row.status == SubmissionStatus.skipped
        assert row.error_code in {
            "community_unavailable",
            "account_gender_mismatch",
            "media_missing",
        }
        sender, seen, _ = mock(sessions, data[4])
        await sender.tick(row.id)
        assert seen == []
    else:
        with pytest.raises(ConflictError):
            await start(sessions, data)
        assert (await get(sessions, data[0], Campaign)).status != CampaignStatus.running


@pytest.mark.parametrize(
    "problem",
    [
        "cancelled",
        "write_disabled",
        "inactive",
        "token",
        "missing_file",
        "disabled_media",
        "outside_allowlist",
    ],
)
async def test_runtime_preconditions_do_not_write(sessions, tmp_path, problem):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    async with sessions() as s, s.begin():
        if problem == "cancelled":
            await cancel_campaign(s, data[0])
        if problem == "inactive":
            (await s.get(Account, data[1])).status = AccountStatus.disabled
        if problem == "token":
            (await s.get(Account, data[1])).encrypted_access_token = None
        asset = await s.get(MediaAsset, data[2])
        if problem == "disabled_media":
            asset.enabled = False
        if problem == "missing_file":
            data[4].path(asset.storage_key).unlink()
    sender, seen, _ = mock(
        sessions,
        data[4],
        writes=problem != "write_disabled",
        allowlist=frozenset({999}) if problem == "outside_allowlist" else frozenset(),
    )
    await sender.tick(data[3][0])
    assert seen == []
    if problem == "outside_allowlist":
        row = await get(sessions, data[3][0])
        assert row.status == SubmissionStatus.pending
        assert row.attempt_count == 0


async def test_pilot_scope_and_lifecycle_and_cancellation(sessions, tmp_path):
    data = await seed(sessions, tmp_path, count=3)
    await start(sessions, data, limit=1)
    assert (await get(sessions, data[3][1])).error_code == "pilot_scope_excluded"
    sender, _, _ = mock(sessions, data[4])
    await sender.tick(data[3][0])
    assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.monitoring
    async with sessions() as s, s.begin():
        (await s.get(Submission, data[3][0])).status = SubmissionStatus.published
    await refresh_campaigns(sessions)
    assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.completed
    async with sessions() as s, s.begin():
        with pytest.raises(ConflictError):
            await cancel_campaign(s, data[0])


async def test_cancel_during_upload_prevents_wall_post(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)

    async def cancel(method, params):
        if method == "photos.saveWallPhoto":
            async with sessions() as s, s.begin():
                await cancel_campaign(s, data[0])

    sender, seen, _ = mock(sessions, data[4], hook=cancel)
    await sender.tick(data[3][0])
    assert "wall.post" not in [m for m, _ in seen]
    assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.cancelled


async def test_start_api_preflight_cancel_never_call_vk(client, sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    # Override local storage directory, never credentials.
    client._transport.app.state.vk_client.settings.media_storage_dir = tmp_path
    cid, aid = data[:2]
    report = await client.post(
        f"/api/v1/campaigns/{cid}/preflight", json={"account_id": str(aid), "max_submissions": 1}
    )
    assert report.status_code == 200 and report.json()["ready"]
    response = await client.post(
        f"/api/v1/campaigns/{cid}/start", json={"account_id": str(aid), "max_submissions": 1}
    )
    assert response.status_code == 200 and response.json()["account_id"] == str(aid)
    assert "mock-only" not in response.text
    assert (
        await client.post(f"/api/v1/campaigns/{cid}/start", json={"account_id": str(aid)})
    ).status_code == 409
    assert (await client.post(f"/api/v1/campaigns/{cid}/cancel")).json()["status"] == "cancelled"


@pytest.mark.parametrize(
    "reason,phase,receipt,ready",
    [
        (CAMPAIGN_COMMUNITY_EXCLUDED, None, None, True),
        ("media_missing", None, None, False),
        (CAMPAIGN_COMMUNITY_EXCLUDED, "wall_post_started", None, False),
        (CAMPAIGN_COMMUNITY_EXCLUDED, None, 42, False),
    ],
)
async def test_preflight_manual_exclusions_preserve_send_guards(
    sessions, tmp_path, reason, phase, receipt, ready
):
    data = await seed(sessions, tmp_path, count=2)
    cid, aid, _, ids, storage = data
    async with sessions() as session, session.begin():
        excluded = await session.get(Submission, ids[0])
        excluded.status = SubmissionStatus.skipped
        excluded.error_code = reason
        excluded.error_message = "Reviewer excluded this community"
        excluded.vk_send_phase = phase
        excluded.vk_send_receipt_post_id = receipt
    async with sessions() as session:
        report, _ = await preflight(session, cid, aid, None, storage, Settings(_env_file=None))
        assert report["ready"] is ready
        if reason == CAMPAIGN_COMMUNITY_EXCLUDED:
            assert report["intended"] == 1
            assert ids[0] not in report["_assignments"]
    if not ready:
        with pytest.raises(ConflictError):
            await start(sessions, data)
        return
    await start(sessions, data)
    excluded = await get(sessions, ids[0])
    assert excluded.status == SubmissionStatus.skipped
    assert excluded.error_code == CAMPAIGN_COMMUNITY_EXCLUDED
    assert excluded.error_message == "Reviewer excluded this community"
    assert excluded.vk_send_phase is None
    assert (await get(sessions, ids[1])).vk_send_phase == "queued"


@pytest.mark.parametrize(
    "mode",
    [
        "protocol",
        "rejected",
        "readback_exhausted",
        "wrong_author",
        "wrong_audio",
        "wrong_photo",
        "published",
    ],
)
async def test_no_resend_on_rejection_or_unverifiable_readback(sessions, tmp_path, mode):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    sender, seen, post = mock(sessions, data[4], empty=100 if mode == "readback_exhausted" else 0)
    original = sender.client.create_wall_post
    from dropgrid.integrations.vk.errors import VKPermissionError, VKProtocolError

    async def boundary(params, **kwargs):
        if mode == "rejected":
            seen.append(("wall.post", {}))
            raise VKPermissionError("wall.post", "Permission denied", 15, 1134)
        receipt = await original(params, **kwargs)
        if mode == "protocol":
            raise VKProtocolError("wall.post", "Unparseable successful response")
        if mode == "wrong_author":
            post["from_id"] = 123
        if mode == "wrong_audio":
            post["attachments"][1]["audio"]["id"] = 999
        if mode == "wrong_photo":
            post["attachments"][0]["photo"]["owner_id"] = USER
        if mode == "published":
            post["post_type"] = "post"
        return receipt

    sender.client.create_wall_post = boundary
    for _ in range(10):
        await sender.tick(sid)
        await due(sessions, sid)
    calls = [m for m, _ in seen]
    assert calls.count("wall.post") == 1
    row = await get(sessions, sid)
    if mode == "rejected":
        assert row.status == SubmissionStatus.failed and row.error_code == "vk_rejected_15"
        assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.failed
    elif mode == "protocol":
        assert row.error_code == "wall_post_outcome_unknown"
    else:
        assert (
            row.vk_send_receipt_post_id == 42 and row.error_code == "suggestion_readback_exhausted"
        )
        assert calls.count("wall.getById") == 6
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 0


async def test_success_then_crash_before_receipt_persistence_is_quarantined(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4])
    original = sender._save

    async def interrupted(claim, **changes):
        if changes.get("vk_send_phase") == "receipt_received":
            raise Crash
        return await original(claim, **changes)

    sender._save = interrupted
    sid = data[3][0]
    with pytest.raises(Crash):
        await sender.tick(sid)
    await due(sessions, sid)
    await sender.tick(sid)
    row = await get(sessions, sid)
    assert row.vk_send_receipt_post_id is None and row.error_code == "wall_post_outcome_unknown"
    assert [m for m, _ in seen].count("wall.post") == 1


async def test_readback_recovery_after_cancel_with_write_gate_off(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4], empty=1)
    sid = data[3][0]
    await sender.tick(sid)
    async with sessions() as s, s.begin():
        await cancel_campaign(s, data[0])
    sender.client.settings.vk_write_enabled = False
    await due(sessions, sid)
    await sender.tick(sid)
    assert (await get(sessions, sid)).status == SubmissionStatus.submitted
    assert [m for m, _ in seen].count("wall.post") == 1
    assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.cancelled


async def test_stale_lease_cannot_commit_receipt_or_write_boundary(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4])
    async with sender._claimed(data[3][0]) as claim:
        assert claim is not None
    await due(sessions, claim.id)
    async with sender._claimed(claim.id) as replacement:
        assert replacement is not None
        assert replacement.vk_send_guid == claim.vk_send_guid
        assert replacement.vk_send_lease_token != claim.vk_send_lease_token
        assert not await sender._save(claim, vk_send_receipt_post_id=123)
        assert not await sender._wall_boundary(claim)
    assert seen == []


async def test_not_found_is_terminal_completed(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    async with sessions() as s, s.begin():
        (await s.get(Submission, data[3][0])).status = SubmissionStatus.not_found
    await refresh_campaigns(sessions)
    assert (await get(sessions, data[0], Campaign)).status == CampaignStatus.completed


async def test_vk_copies_user_owned_upload_to_canonical_group_photo(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4], user_owned_upload=True)
    await sender.tick(data[3][0])
    row = await get(sessions, data[3][0])
    assert row.status == SubmissionStatus.submitted
    assert (row.vk_photo_upload_owner_id, row.vk_photo_upload_id) == (USER, 101)
    assert (row.vk_canonical_photo_owner_id, row.vk_canonical_photo_id) == (-GROUP, 1101)
    assert row.vk_send_receipt_post_id == row.vk_suggested_post_id == 42
    assert [method for method, _ in seen].count("wall.post") == 1
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 1


def stale_suggestion(post_id, days_ago, from_id=USER, post_type="suggest", owner=-GROUP):
    date = int((utcnow() - timedelta(days=days_ago)).timestamp())
    return {
        "id": post_id,
        "owner_id": owner,
        "from_id": from_id,
        "date": date,
        "post_type": post_type,
    }


async def tracked_old_suggestion(sessions, data, post_id, *, status=CampaignStatus.cancelled):
    """A suggestion from an earlier campaign that is still on moderation."""
    cid, aid, _, ids, _ = data
    async with sessions() as s, s.begin():
        current = await s.get(Campaign, cid)
        target = await s.get(Submission, ids[0])
        old = Campaign(
            name="Earlier",
            grid_id=current.grid_id,
            track_url=current.track_url,
            status=status,
        )
        s.add(old)
        await s.flush()
        row = Submission(
            campaign_id=old.id,
            community_id=target.community_id,
            account_id=aid,
            status=SubmissionStatus.submitted,
            vk_suggested_post_id=post_id,
            vk_suggested_at=utcnow() - timedelta(days=6),
            vk_next_check_at=utcnow(),
        )
        s.add(row)
        await s.flush()
        return row.id


async def test_stale_own_suggestions_are_deleted_before_a_new_one(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    tracked = await tracked_old_suggestion(sessions, data, 7)
    sender, seen, _ = mock(
        sessions,
        data[4],
        suggestions=[
            stale_suggestion(7, 6),
            stale_suggestion(8, 1),
            stale_suggestion(9, 6, from_id=USER + 1),
            stale_suggestion(10, 6, post_type="post"),
        ],
    )
    assert await sender.tick(data[3][0])
    assert [m for m, _ in seen][:4] == [
        "groups.getById",
        "wall.get",
        "wall.delete",
        "photos.getWallUploadServer",
    ]
    deletes = [params for method, params in seen if method == "wall.delete"]
    assert deletes == [
        {
            "owner_id": [str(-GROUP)],
            "post_id": ["7"],
            "access_token": deletes[0]["access_token"],
            "v": deletes[0]["v"],
        }
    ]
    assert [m for m, _ in seen].count("wall.post") == 1
    old = await get(sessions, tracked)
    assert old.status == SubmissionStatus.not_found and old.error_code == "suggestion_withdrawn"
    assert old.vk_next_check_at is None
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.submitted


async def test_cleanup_keeps_suggestions_from_another_active_campaign(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    tracked = await tracked_old_suggestion(sessions, data, 7, status=CampaignStatus.monitoring)
    sender, seen, _ = mock(sessions, data[4], suggestions=[stale_suggestion(7, 6)])
    assert await sender.tick(data[3][0])
    assert "wall.delete" not in [method for method, _ in seen]
    assert (await get(sessions, tracked)).status == SubmissionStatus.submitted


@pytest.mark.parametrize("failure", ["lookup", "delete"])
async def test_failed_cleanup_never_blocks_the_new_suggestion(sessions, tmp_path, failure):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    tracked = await tracked_old_suggestion(sessions, data, 7)
    sender, seen, _ = mock(
        sessions,
        data[4],
        suggestions=[stale_suggestion(7, 6)],
        error="wall.get" if failure == "lookup" else None,
        delete_error=15 if failure == "delete" else None,
    )
    assert await sender.tick(data[3][0])
    methods = [m for m, _ in seen]
    assert methods.count("wall.delete") == (failure == "delete")
    assert methods.count("wall.post") == 1
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.submitted
    assert (await get(sessions, tracked)).status == SubmissionStatus.submitted


async def test_cleanup_respects_the_configured_age(sessions, tmp_path, monkeypatch):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[4], suggestions=[stale_suggestion(7, 6)])
    monkeypatch.setattr(sender.client.settings, "vk_stale_suggestion_days", 7)
    assert await sender.tick(data[3][0])
    assert "wall.delete" not in [m for m, _ in seen]


async def test_join_before_upload_only_when_needed(sessions, tmp_path):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(
        sessions,
        data[-1],
        allowlist=frozenset({GROUP}),
        access={"can_suggest": 0},
        after_join={"can_suggest": 1, "is_member": 1},
    )
    assert await sender.tick(data[3][0])
    assert [m for m, _ in seen][:4] == [
        "groups.getById",
        "groups.join",
        "groups.getById",
        "wall.get",
    ]
    assert [m for m, _ in seen].count("groups.join") == 1
    assert [m for m, _ in seen].count("wall.post") == 1
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.submitted


@pytest.mark.parametrize(
    "access",
    [
        {"can_suggest": 1, "is_member": 0},
        {"can_suggest": 1, "is_member": 1},
        {"can_suggest": None, "is_member": None},
    ],
)
async def test_no_unnecessary_join(sessions, tmp_path, access):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[-1], access=access)
    await sender.tick(data[3][0])
    assert "groups.join" not in [m for m, _ in seen]
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.submitted


@pytest.mark.parametrize(
    "access",
    [
        {"can_suggest": 0, "is_member": 1},
        {"can_suggest": 0, "is_member": None},
        {"can_suggest": 0, "is_closed": 1},
        {"can_suggest": 0, "deactivated": "banned"},
    ],
)
async def test_denied_access_blocks_before_upload(sessions, tmp_path, access):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(sessions, data[-1], access=access)
    await sender.tick(data[3][0])
    assert [m for m, _ in seen] == ["groups.getById"]
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.failed
    assert (await get(sessions, data[3][0])).error_code == "suggestion_access_denied"


@pytest.mark.parametrize(
    "after",
    [
        {"can_suggest": 0, "is_member": 1},
        {"can_suggest": 1, "is_member": 0},
        {"can_suggest": None, "is_member": 1},
    ],
)
async def test_join_must_grant_access_before_upload(sessions, tmp_path, after):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(
        sessions,
        data[-1],
        allowlist=frozenset({GROUP}),
        access={"can_suggest": 0},
        after_join=after,
    )
    await sender.tick(data[3][0])
    assert [m for m, _ in seen] == ["groups.getById", "groups.join", "groups.getById"]
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.failed


@pytest.mark.parametrize("failure", ["timeout", 5, 6, 9, 14, 15])
async def test_join_failure_never_retried_or_uploaded(sessions, tmp_path, failure):
    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sender, seen, _ = mock(
        sessions,
        data[-1],
        allowlist=frozenset({GROUP}),
        access={"can_suggest": 0},
        error="groups.join" if failure == "timeout" else None,
        join_error=failure if isinstance(failure, int) else None,
    )
    await sender.tick(data[3][0])
    assert not await sender.tick(data[3][0])
    assert [m for m, _ in seen] == ["groups.getById", "groups.join"]
    assert (await get(sessions, data[3][0])).status == SubmissionStatus.failed
    expected = "suggestion_access_denied" if failure == 15 else "community_join_failed"
    assert (await get(sessions, data[3][0])).error_code == expected


async def test_exact_receipt_pins_recording_and_next_copy_is_verified(sessions, tmp_path):
    data = await seed(sessions, tmp_path, count=2)
    await start(sessions, data)
    fields = {"track_id": 12345, "file_id": "same-file", "release_audio_id": "same-release"}
    sender, seen, post = mock(sessions, data[-1], audio_fields=fields)
    assert await sender.tick(data[3][0])
    campaign = await get(sessions, data[0], Campaign)
    assert campaign.vk_audio_fingerprint["track_id"] == 12345
    original = sender.client.create_wall_post

    async def remapped(params, **kwargs):
        receipt = await original(params, **kwargs)
        post["attachments"][1]["audio"].update(owner_id=2000000001, id=456241111)
        return receipt

    sender.client.create_wall_post = remapped
    await due(sessions, data[3][1])
    assert await sender.tick(data[3][1])
    row = await get(sessions, data[3][1])
    assert row.status == SubmissionStatus.submitted
    assert (row.vk_audio_owner_id, row.vk_audio_id) == (2000000001, 456241111)
    assert [m for m, _ in seen].count("wall.post") == 2


async def test_read_only_reconciliation_uses_receipt_without_resending(sessions, tmp_path):
    from dropgrid.services.receipt_reconciliation import pin_audio_anchor, reconcile_receipt

    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    fields = {"track_id": 12345, "file_id": "same-file", "release_audio_id": "same-release"}
    sender, seen, post = mock(sessions, data[-1], audio_fields=fields)
    sid = data[3][0]
    assert await sender.tick(sid)
    # Emulate an older campaign whose exact-ID receipt predates the new column.
    async with sessions() as session, session.begin():
        campaign = await session.get(Campaign, data[0])
        campaign.vk_audio_fingerprint = None
    seen.clear()
    assert await pin_audio_anchor(sessions, sender.client, Tokens(), sid)
    assert [m for m, _ in seen] == ["wall.getById"]
    # Restore a quarantined receipt without resetting GUID or upload attempts.
    async with sessions() as session, session.begin():
        row = await session.get(Submission, sid)
        row.status = SubmissionStatus.sending
        row.vk_send_phase = "readback_pending"
        row.vk_send_readback_attempts = 6
        row.error_code = "suggestion_readback_exhausted"
        row.vk_suggested_post_id = None
        row.submitted_at = None
        asset = await session.get(MediaAsset, data[2])
        asset.usage_count = 0
    post["attachments"][1]["audio"].update(owner_id=2000000001, id=456241111)
    seen.clear()
    assert await reconcile_receipt(sessions, sender.client, Tokens(), sid) == "verified"
    row = await get(sessions, sid)
    assert row.status == SubmissionStatus.submitted and row.vk_send_phase == "verified"
    assert row.vk_send_guid == sid and row.attempt_count == 1
    assert row.vk_send_readback_attempts == 6 and row.vk_send_receipt_post_id == 42
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 1
    assert await reconcile_receipt(sessions, sender.client, Tokens(), sid) == "not_eligible"
    assert [m for m, _ in seen] == ["wall.getById"]
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 1


@pytest.mark.parametrize("kind", ["missing_photo", "deleted", "wrong_recording", "unknown_write"])
async def test_reconciliation_does_not_invent_success(sessions, tmp_path, kind):
    from dropgrid.services.receipt_reconciliation import reconcile_receipt

    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    sender, seen, post = mock(sessions, data[-1])
    async with sessions() as session, session.begin():
        row = await session.get(Submission, sid)
        row.status = SubmissionStatus.sending
        row.vk_send_phase = "readback_pending" if kind != "unknown_write" else "wall_post_started"
        row.vk_send_receipt_post_id = 42 if kind != "unknown_write" else None
        row.vk_send_guid = sid
        row.attempt_count = 1
        row.vk_send_readback_attempts = 6
    if kind == "missing_photo":
        post["attachments"] = post["attachments"][1:]
    if kind == "deleted":
        post["is_deleted"] = True
    if kind == "wrong_recording":
        post["attachments"][1]["audio"]["id"] = 999
    result = await reconcile_receipt(sessions, sender.client, Tokens(), sid)
    assert result == (
        "unavailable"
        if kind == "deleted"
        else "not_eligible"
        if kind == "unknown_write"
        else "needs_review"
    )
    assert (await get(sessions, sid)).status == SubmissionStatus.sending
    assert all(m == "wall.getById" for m, _ in seen)
    assert (await get(sessions, data[2], MediaAsset)).usage_count == 0


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "old_id",
        "new_id",
        "photo",
        "recording",
        "missing_audio",
        "wall",
        "date",
        "active_lease",
    ],
)
async def test_publication_recovery_requires_explicit_link_and_actual_post(sessions, tmp_path, bad):
    from dropgrid.integrations.vk.models import VKNotification
    from dropgrid.services.receipt_reconciliation import reconcile_published_receipt

    data = await seed(sessions, tmp_path)
    await start(sessions, data)
    sid = data[3][0]
    sender, seen, post = mock(sessions, data[-1])
    async with sessions() as session, session.begin():
        row = await session.get(Submission, sid)
        row.status = SubmissionStatus.sending
        row.vk_send_phase = "readback_pending"
        row.vk_send_receipt_post_id = 42
        row.vk_send_guid = sid
        row.vk_send_readback_attempts = 6
        row.vk_send_started_at = utcnow() - timedelta(minutes=5)
        if bad == "active_lease":
            row.vk_send_lease_until = utcnow() + timedelta(minutes=5)
    post["id"] = 900
    post["post_type"] = "post"
    post["from_id"] = -GROUP
    event = VKNotification(
        type="wall_publish",
        date=post["date"],
        feedback={
            "id": 900,
            "owner_id": -GROUP,
            "to_id": -GROUP,
            "attachments": [
                {"type": "photo", "photo": {"owner_id": -GROUP, "id": 100, "post_id": 42}},
            ],
        },
    )
    if bad == "old_id":
        event.feedback["attachments"][0]["photo"]["post_id"] = 41
    if bad == "new_id":
        event.feedback["id"] = 901
    if bad == "photo":
        event.feedback["attachments"][0]["photo"]["id"] = 999
    if bad == "recording":
        post["attachments"][1]["audio"]["id"] = 999
    if bad == "missing_audio":
        post["attachments"] = post["attachments"][:1]
    if bad == "wall":
        post["owner_id"] = -GROUP - 1
    if bad == "date":
        post["date"] = int((utcnow() - timedelta(days=2)).timestamp())
    result = await reconcile_published_receipt(sessions, sender.client, Tokens(), sid, event)
    row = await get(sessions, sid)
    if bad in (None, "recording", "missing_audio"):
        assert result == "verified" and row.status == SubmissionStatus.published
        assert row.vk_monitor_evidence["audio_match"] is (bad is None)
        assert row.error_code == (None if bad is None else "published_audio_unverified")
        assert row.vk_published_post_id == 900 and row.vk_suggested_post_id == 42
        assert row.published_at and row.submitted_at is None and row.vk_suggested_at is None
        assert row.vk_send_guid == sid and row.vk_send_readback_attempts == 6
        assert (
            await reconcile_published_receipt(sessions, sender.client, Tokens(), sid, event)
            == "not_eligible"
        )
        assert (await get(sessions, data[2], MediaAsset)).usage_count == 1
    else:
        assert result != "verified" and row.status == SubmissionStatus.sending
        assert (await get(sessions, data[2], MediaAsset)).usage_count == 0
    assert all(m == "wall.getById" for m, _ in seen)


@pytest.mark.parametrize("alternative_ready", [True, False])
async def test_receipt_in_another_campaign_blocks_photo_before_vk_write(
    sessions, tmp_path, alternative_ready
):
    data = await seed(sessions, tmp_path)
    cid, aid, original_id, (sid,), storage = data
    await start(sessions, data)
    output = BytesIO()
    Image.new("RGB", (800, 800), "red").save(output, "JPEG")
    contents = output.getvalue()
    digest = hashlib.sha256(contents).hexdigest()
    key = f"{digest[:2]}/{digest}.jpg"
    alternative_path = storage.path(key)
    alternative_path.parent.mkdir(parents=True, exist_ok=True)
    alternative_path.write_bytes(contents)
    async with sessions() as db, db.begin():
        current = await db.get(Submission, sid)
        campaign = await db.get(Campaign, cid)
        previous = Campaign(
            name="Other campaign",
            grid_id=campaign.grid_id,
            track_url=campaign.track_url,
            status=CampaignStatus.running,
        )
        alternative = MediaAsset(
            storage_key=key,
            sha256=digest,
            width=800,
            height=800,
            mime_type="image/jpeg",
        )
        db.add_all([previous, alternative])
        await db.flush()
        alternative_id = alternative.id
        db.add(
            Submission(
                campaign_id=previous.id,
                community_id=current.community_id,
                account_id=aid,
                media_asset_id=original_id,
                status=SubmissionStatus.sending,
                vk_send_phase="receipt_received",
                vk_send_receipt_post_id=432,
            )
        )
        selection = PhotoSelectionSession(
            campaign_id=cid,
            submission_id=sid,
            community_id=current.community_id,
            baseline_rank=1,
            proposed_rank=1,
            chosen_rank=1,
            confirmed_at=utcnow(),
        )
        db.add(selection)
        await db.flush()
        selection_id = selection.id
        db.add(
            PhotoSelectionCandidate(
                selection_session_id=selection.id,
                rank=2,
                provider="library",
                source_identity=str(alternative.id),
                media_asset_id=alternative.id,
                features={},
                candidate={},
                operator_rating=None if alternative_ready else "dislike",
            )
        )
    sender, seen, _ = mock(sessions, storage)
    assert await sender.tick(sid)
    row = await get(sessions, sid)
    assert (await get(sessions, selection_id, PhotoSelectionSession)).chosen_rank == 1
    if alternative_ready:
        assert row.media_asset_id == alternative_id
        assert row.status == SubmissionStatus.submitted
        assert [method for method, _ in seen].count("wall.post") == 1
        assert (await get(sessions, alternative_id, MediaAsset)).usage_count == 1
    else:
        assert row.status == SubmissionStatus.skipped
        assert row.error_code == "photo_overlap_no_alternative"
        assert not seen
