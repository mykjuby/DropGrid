from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from dropgrid.api.activity import list_activity
from dropgrid.db.models import Community, PhotoOperationJob, ReferenceSyncJob, utcnow
from dropgrid.photos.conflicts import PhotoConflict
from dropgrid.photos.operation_jobs import OperationInput, PhotoJobs
from dropgrid.photos.progress import emit
from dropgrid.photos.reference_jobs import ReferenceJobs
from dropgrid.photos.reference_schemas import PhotoPreviewRead, ReferenceSyncInput

pytestmark = pytest.mark.integration


async def test_preview_durable_progress_conflict_result_and_activity(sessions, monkeypatch):
    async with sessions() as session, session.begin():
        row = Community(domain="accord", name="Honda Accord")
        session.add(row)
        await session.flush()
        cid = row.id
    engine = SimpleNamespace(planner=None, visual=None)
    jobs = PhotoJobs(engine, SimpleNamespace(sessions=sessions))

    async def preview(*args):
        await emit("pinterest_search", 2, 4)
        current = await jobs.latest(cid, "preview")
        assert current["state"] == "running" and current["current"] == 2
        async with sessions() as session:
            activities = await list_activity(session)
            assert activities[0].percent == 50
            assert activities[0].state == "running"
        return PhotoPreviewRead(
            community_id=cid,
            category="Honda",
            references=[],
            category_only=[],
            community_aware=[],
            warnings=["pinterest_fallback_used"],
        )

    monkeypatch.setattr("dropgrid.photos.operation_jobs.photo_preview", preview)
    queued = await jobs.enqueue(cid, OperationInput(kind="preview"))
    assert queued["state"] == "queued"
    with pytest.raises(PhotoConflict):
        await jobs.enqueue(cid, OperationInput(kind="archive"))
    with pytest.raises(PhotoConflict):
        await ReferenceJobs(SimpleNamespace(sessions=sessions)).enqueue(cid, ReferenceSyncInput())
    assert await jobs.tick() == 1 and await jobs.tick() == 0
    restored = await PhotoJobs(engine, SimpleNamespace(sessions=sessions)).latest(cid, "preview")
    assert restored["state"] == "ready" and restored["result"]["warnings"] == [
        "pinterest_fallback_used"
    ]
    async with sessions() as session:
        item = (await list_activity(session))[0]
        assert item.state == "warning" and item.label.endswith("Honda Accord")
        assert item.message == "Pinterest недоступен — использован резервный источник"


async def test_photo_job_failure_sanitized_and_exhausted_lease(sessions, monkeypatch):
    async with sessions() as session, session.begin():
        row = Community(domain="bmw")
        session.add(row)
        await session.flush()
        cid = row.id

    async def fail(*args):
        raise RuntimeError("secret token and raw response")

    monkeypatch.setattr("dropgrid.photos.operation_jobs.photo_preview", fail)
    jobs = PhotoJobs(SimpleNamespace(planner=None, visual=None), SimpleNamespace(sessions=sessions))
    await jobs.enqueue(cid, OperationInput(kind="preview"))
    await jobs.tick()
    result = await jobs.latest(cid, "preview")
    assert result["error_code"] == "photo_operation_failed" and "secret" not in str(result)
    await jobs.enqueue(cid, OperationInput(kind="archive"))
    async with sessions() as session, session.begin():
        active = await session.scalar(
            select(PhotoOperationJob).where(PhotoOperationJob.state == "queued")
        )
        active.attempts = 2
        active.lease_until = utcnow() - timedelta(seconds=1)
    await jobs.tick()
    assert (await jobs.latest(cid, "archive"))["error_code"] == "photo_worker_interrupted"


async def test_activity_api_only_safe_read_model(client, sessions):
    async with sessions() as session, session.begin():
        row = Community(domain="test")
        session.add(row)
        await session.flush()
        session.add(
            ReferenceSyncJob(
                community_id=row.id, state="failed", error_code="sensitive-untrusted-data"
            )
        )
    response = await client.get("/api/v1/activity")
    assert response.status_code == 200
    item = response.json()[0]
    assert item["state"] == "failed" and "sensitive" not in response.text
    assert "result" not in item and "payload" not in item


@pytest.mark.parametrize(
    ("state", "error_code", "expected"),
    [
        ("transient", "media_context_incomplete", "warning"),
        ("failed", "vk_account_unavailable", "failed"),
        ("transient", "media_preparation_temporary_failure", "failed"),
    ],
)
async def test_media_activity_explains_partial_references(
    client, sessions, state, error_code, expected
):
    from dropgrid.db.models import Account, Grid, MediaPreparationJob

    async with sessions() as session, session.begin():
        account = Account(name="Test")
        grid = Grid(name="Test")
        community = Community(domain="xabkr", name="khabarovskiy kray♡")
        session.add_all([account, grid, community])
        await session.flush()
        job = MediaPreparationJob(
            grid_id=grid.id,
            community_id=community.id,
            account_id=account.id,
            state=state,
            error_code=error_code,
            result={"reference_count": 9, "reference_target": 12, "private": "untrusted secret"},
        )
        session.add(job)
        await session.flush()
        jid = job.id
    response = await client.get("/api/v1/activity")
    item = next(row for row in response.json() if row["id"] == f"media:{jid}")
    assert item["state"] == expected
    assert "secret" not in response.text
    if expected == "warning":
        assert item["current"] == 9 and item["total"] == 12
        assert item["stage"] == "Недостаточно референсов"
        assert "9 из 12" in item["message"] and "сохранены" in item["message"]
        assert "Автоматический повтор не запланирован" in item["message"]
    async with sessions() as session:
        unchanged = await session.get(MediaPreparationJob, jid)
        assert unchanged.state == state and unchanged.error_code == error_code


async def test_archive_job_routes_progress_and_recovers_read_result(sessions, monkeypatch):
    from dropgrid.photos.reference_schemas import ArchiveSyncRead

    async with sessions() as session, session.begin():
        row = Community(domain="archive")
        session.add(row)
        await session.flush()
        cid = row.id
    jobs = PhotoJobs(SimpleNamespace(), SimpleNamespace(sessions=sessions))

    async def sync(service, community_id, account_id, max_pages):
        assert community_id == cid and max_pages == 20
        await emit("archive_seek", 3, min_age_days=180, max_age_days=540)
        await emit("archive_scan", 100, 300, photos=12)
        current = await jobs.latest(cid, "archive")
        assert current["counters"]["photos"] == 12 and current["current"] == 100
        return ArchiveSyncRead(posts_scanned=100, candidates_discovered=12)

    monkeypatch.setattr("dropgrid.photos.operation_jobs.ArchiveDiscovery.sync", sync)
    await jobs.enqueue(cid, OperationInput(kind="archive"))
    await jobs.tick()
    row = await jobs.latest(cid, "archive")
    assert row["state"] == "ready" and row["result"]["candidates_discovered"] == 12


async def test_activity_observes_sender_and_monitor_without_exposing_evidence(sessions):
    from dropgrid.db.models import Campaign, Grid, Submission
    from dropgrid.domain.enums import SubmissionStatus

    async with sessions() as session, session.begin():
        grid = Grid(name="Test grid")
        community = Community(domain="test-wall")
        session.add_all([grid, community])
        await session.flush()
        campaign = Campaign(name="Campaign", grid_id=grid.id, track_url="https://vk.com/audio1_2")
        session.add(campaign)
        await session.flush()
        row = Submission(
            campaign_id=campaign.id,
            community_id=community.id,
            status=SubmissionStatus.submitted,
            vk_send_started_at=utcnow() - timedelta(minutes=1),
            submitted_at=utcnow(),
            vk_last_checked_at=utcnow(),
            vk_next_check_at=utcnow() + timedelta(hours=1),
            error_message="untrusted secret",
            vk_monitor_evidence={"secret": "vendor data"},
        )
        session.add(row)
        await session.flush()
        identity = row.id
    async with sessions() as session:
        items = await list_activity(session)
        assert {item.kind for item in items} == {"sending", "monitoring"}
        assert all(item.state == "success" for item in items)
        assert "secret" not in str(items)
    async with sessions() as session, session.begin():
        row = await session.get(Submission, identity)
        row.vk_monitor_lease_until = utcnow() + timedelta(minutes=1)
    async with sessions() as session:
        items = await list_activity(session)
        assert next(item for item in items if item.kind == "monitoring").state == "running"
    async with sessions() as session, session.begin():
        row = await session.get(Submission, identity)
        row.status = SubmissionStatus.pending
        row.vk_send_next_at = utcnow() + timedelta(minutes=1)
    async with sessions() as session:
        items = await list_activity(session)
        assert next(item for item in items if item.kind == "sending").state == "queued"
    async with sessions() as session, session.begin():
        row = await session.get(Submission, identity)
        row.status = SubmissionStatus.failed
        row.error_code = "photo_upload_invalid_response"
    async with sessions() as session:
        items = await list_activity(session)
        sending = next(item for item in items if item.kind == "sending")
        assert sending.state == "failed" and "test-wall" in sending.label
        assert "Отправка поста" in sending.label
        assert "Пост не отправлен" in sending.message
        assert "untrusted secret" not in str(items)
    async with sessions() as session, session.begin():
        row = await session.get(Submission, identity)
        row.status = SubmissionStatus.pending
        row.error_code = "photo_upload_retry"
        row.vk_send_next_at = utcnow() + timedelta(minutes=15)
    async with sessions() as session:
        sending = next(item for item in await list_activity(session) if item.kind == "sending")
        assert sending.state == "waiting" and sending.next_attempt_at is not None
        assert "повторной загрузки" in sending.stage
        assert "Ожидается повторная попытка" in sending.message


async def test_activity_keeps_old_active_job_when_recent_history_is_full(sessions):
    async with sessions() as session, session.begin():
        community = Community(domain="long-running")
        session.add(community)
        await session.flush()
        session.add(
            ReferenceSyncJob(
                community_id=community.id,
                state="embedding",
                updated_at=utcnow() - timedelta(days=1),
            )
        )
        session.add_all(
            [ReferenceSyncJob(community_id=community.id, state="ready") for _ in range(105)]
        )
    async with sessions() as session:
        activities = await list_activity(session)
        assert activities[0].state == "running"
        assert sum(item.state == "success" for item in activities) == 100


async def test_campaign_with_saved_receipts_stays_above_recent_checks(client, sessions):
    from dropgrid.db.models import Campaign, Grid, Submission
    from dropgrid.domain.enums import CampaignStatus, SubmissionStatus

    async with sessions() as session, session.begin():
        grid = Grid(name="Grid")
        first, second = Community(domain="first-wall"), Community(domain="second-wall")
        session.add_all([grid, first, second])
        await session.flush()
        campaign = Campaign(
            name="Campaign with unverified receipts",
            grid_id=grid.id,
            track_url="https://vk.com/audio1_2",
            status=CampaignStatus.running,
        )
        session.add(campaign)
        await session.flush()
        campaign_id = campaign.id
        older = utcnow() - timedelta(hours=2)
        session.add_all(
            [
                Submission(
                    campaign_id=campaign_id,
                    community_id=first.id,
                    status=SubmissionStatus.sending,
                    error_code="suggestion_readback_exhausted",
                    vk_send_receipt_post_id=1,
                    updated_at=older,
                ),
                Submission(
                    campaign_id=campaign_id,
                    community_id=second.id,
                    status=SubmissionStatus.published,
                    vk_send_receipt_post_id=2,
                    updated_at=older,
                ),
                *[ReferenceSyncJob(community_id=first.id, state="ready") for _ in range(105)],
            ]
        )

    first_activity = (await client.get("/api/v1/activity")).json()[0]
    assert first_activity["id"] == f"campaign:{campaign_id}"
    assert first_activity["target_url"] == f"/campaign-progress?campaign={campaign_id}"
    assert first_activity["current"] == 1
    assert first_activity["counters"]["ID от VK"] == 2
    stats = (await client.get(f"/api/v1/campaigns/{campaign_id}/stats")).json()
    assert (stats["total"], stats["vk_receipts"], stats["send_confirmed"]) == (2, 2, 1)
    assert stats["statuses"]["published"] == stats["send_verification_required"] == 1


@pytest.mark.parametrize(
    "status,lease_seconds,expected",
    [
        ("submitted", None, "waiting"),
        ("submitted", -10, "waiting"),
        ("submitted", 60, "running"),
        ("published", None, "success"),
        ("not_found", None, "warning"),
    ],
)
async def test_campaign_monitoring_waits_without_spinning_or_mutating_receipt(
    client, sessions, status, lease_seconds, expected
):
    from dropgrid.db.models import Campaign, Grid, Submission

    async with sessions() as session, session.begin():
        grid = Grid(name="Test")
        community = Community(domain="test-monitor")
        session.add_all([grid, community])
        await session.flush()
        campaign = Campaign(
            name="Controlled test",
            grid_id=grid.id,
            track_url="https://vk.com/audio1_2",
            status="monitoring",
            created_at=utcnow() - timedelta(days=6),
        )
        session.add(campaign)
        await session.flush()
        receipt = Submission(
            campaign_id=campaign.id,
            community_id=community.id,
            status=status,
            submitted_at=utcnow() - timedelta(days=6),
            vk_suggested_post_id=6,
            vk_last_checked_at=utcnow(),
            vk_next_check_at=utcnow() + timedelta(minutes=5),
            vk_monitor_lease_until=utcnow() + timedelta(seconds=lease_seconds)
            if lease_seconds is not None
            else None,
            vk_monitor_evidence={"suggestion_state": "pending", "pending_after_deadline": True},
        )
        session.add(receipt)
        await session.flush()
        cid, sid = campaign.id, receipt.id
        next_check = receipt.vk_next_check_at
    response = await client.get("/api/v1/activity")
    assert response.status_code == 200
    item = next(row for row in response.json() if row["id"] == f"campaign:{cid}")
    assert item["state"] == expected
    if expected == "waiting":
        assert item["stage"] == "Ожидаем модерацию" and "повторная отправка" in item["message"]
    async with sessions() as session:
        receipt = await session.get(Submission, sid)
        assert receipt.status.value == status and receipt.vk_next_check_at == next_check
        assert receipt.vk_suggested_post_id == 6
        assert (await session.get(Campaign, cid)).status.value == "monitoring"


@pytest.mark.parametrize("code", ["suggestion_readback_exhausted", "wall_post_outcome_unknown"])
async def test_exhausted_send_verification_is_manual_warning_not_infinite_activity(sessions, code):
    from dropgrid.db.models import Campaign, Grid, Submission
    from dropgrid.domain.enums import CampaignStatus, SubmissionStatus

    async with sessions() as session, session.begin():
        grid = Grid(name="Review grid")
        community = Community(domain="review-wall")
        session.add_all([grid, community])
        await session.flush()
        campaign = Campaign(
            name="Review campaign",
            grid_id=grid.id,
            track_url="https://vk.com/audio1_2",
            status=CampaignStatus.running,
        )
        session.add(campaign)
        await session.flush()
        row = Submission(
            campaign_id=campaign.id,
            community_id=community.id,
            status=SubmissionStatus.sending,
            error_code=code,
            error_message="untrusted response secret",
            vk_send_phase="readback_pending",
            vk_send_started_at=utcnow() - timedelta(hours=5),
            vk_send_receipt_post_id=42 if code == "suggestion_readback_exhausted" else None,
            vk_send_readback_attempts=6,
        )
        session.add(row)
        await session.flush()
        identity, campaign_id = row.id, campaign.id
    async with sessions() as session:
        activities = await list_activity(session)
        activity = next(a for a in activities if a.id == f"sending:{identity}")
        assert activity.state == "warning" and "Нужна проверка" in activity.stage
        assert activity.next_attempt_at is None and "secret" not in activity.message
        campaign = next(a for a in activities if a.id == f"campaign:{campaign_id}")
        assert campaign.state == "warning" and campaign.counters["Нужна проверка"] == 1
        assert campaign.counters["sending"] == 0
        from dropgrid.services.workflow import campaign_stats

        stats = await campaign_stats(session, campaign_id)
        assert stats.send_verification_required == 1
        assert stats.statuses[SubmissionStatus.sending] == 1
        before = activity.elapsed_seconds
    async with sessions() as session:
        activity = next(a for a in await list_activity(session) if a.id == f"sending:{identity}")
        assert activity.elapsed_seconds == before
        row = await session.get(Submission, identity)
        assert row.status == SubmissionStatus.sending and row.vk_send_readback_attempts == 6
        assert row.error_code == code
        assert row.vk_send_receipt_post_id == (
            42 if code == "suggestion_readback_exhausted" else None
        )
