"""Published-ID snapshots, read-only batched metrics and reproducible exports."""

import asyncio
import csv
import io
from datetime import timedelta
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from dropgrid.config import Settings
from dropgrid.db.models import (
    Account,
    Campaign,
    CampaignReport,
    Community,
    Grid,
    Submission,
    utcnow,
)
from dropgrid.domain.enums import CampaignStatus, SubmissionStatus
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.errors import VKCredentialUnavailableError
from dropgrid.reports.service import CampaignReports, export_csv
from dropgrid.services.catalog import ConflictError, NotFoundError

pytestmark = pytest.mark.integration
TOKEN = "report-secret-sentinel"


class NoWait:
    async def acquire(self, account_id):
        pass


class Tokens:
    async def get_token(self, account_id):
        return SecretStr(TOKEN)


async def seed(sessions, count=6):
    async with sessions() as session, session.begin():
        grid = Grid(name="Reports grid")
        account = Account(name="Reporter")
        session.add_all([grid, account])
        await session.flush()
        campaign = Campaign(
            name="=FORMULA campaign",
            grid_id=grid.id,
            track_url="https://vk.com/audio1_2",
            status=CampaignStatus.monitoring,
        )
        session.add(campaign)
        await session.flush()
        ids = []
        for i in range(count):
            c = Community(domain=f"group{i}", name=f"Group {i}", vk_group_id=100 + i)
            session.add(c)
            await session.flush()
            row = Submission(
                campaign_id=campaign.id,
                community_id=c.id,
                account_id=account.id,
                status=SubmissionStatus.published,
                published_at=utcnow(),
                vk_published_post_id=1000 + i,
                vk_send_receipt_post_id=4,
                error_code="published_audio_unverified" if i == 1 else None,
            )
            session.add(row)
            await session.flush()
            ids.append(row.id)
        return campaign.id, account.id, ids


def service(sessions, values, *, error=False, delay_after=None):
    seen = []

    async def handle(request):
        assert request.url.path.endswith("/wall.getById")
        params = parse_qs(request.content.decode())
        seen.append(params)
        if delay_after is not None and len(seen) > delay_after:
            await asyncio.sleep(0.5)
        if error:
            return httpx.Response(200, json={"error": {"error_code": 5, "error_msg": TOKEN}})
        items = []
        for key in params["posts"][0].split(","):
            owner, pid = map(int, key.rsplit("_", 1))
            index = pid - 1000
            assert pid != 4, "Must request the published ID, never the suggestion ID"
            value = values[index] if isinstance(values, list) else values
            row = {
                "id": pid,
                "owner_id": owner,
                "post_type": "post",
                "access_key": "private-ignore",
            }
            if value == "deleted":
                row["is_deleted"] = True
            elif value != "missing":
                row["views"] = {"count": value}
            items.append(row)
        return httpx.Response(200, json={"response": {"items": items}})

    client = VKClient(
        Settings(_env_file=None, vk_write_enabled=True),
        transport=httpx.MockTransport(handle),
        limiter=NoWait(),
    )
    return CampaignReports(sessions, client, Tokens()), seen


async def test_threshold_zero_unknown_saved_snapshot_and_safe_csv(sessions):
    cid, aid, ids = await seed(sessions)
    reports, seen = service(sessions, [299, 300, 0, "missing", "deleted", 1000])
    report, created = await reports.create(cid)
    assert created and report.state == "collecting" and len(report.entries) == 6
    duplicate, is_new = await reports.create(cid)
    assert duplicate.id == report.id and not is_new
    await reports.generate(report.id)
    result = await reports.get(cid, report.id)
    assert (result.gte300_count, result.lt300_count, result.unavailable_count) == (2, 2, 2)
    assert result.total_views == 1599 and result.state == "ready"
    assert [r.views for r in result.entries if r.bucket == "gte300"] == [1000, 300]
    assert [r.views for r in result.entries if r.bucket == "lt300"] == [299, 0]
    assert all(r.views is None for r in result.entries if r.bucket == "unavailable")
    assert result.entries[1].track_warning
    assert (
        len(seen) == 1
        and TOKEN not in result.model_dump_json()
        and "private-ignore" not in result.model_dump_json()
    )
    assert (
        "_account_id" not in result.model_dump_json() and str(aid) not in result.model_dump_json()
    )
    data = export_csv(result, "gte300")
    assert data.startswith(b"\xef\xbb\xbf")
    lines = list(csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))
    assert len(lines) == 3 and lines[1][0].startswith("'=")
    assert {line[6] for line in lines[1:]} == {"1000", "300"}
    assert "Есть предупреждение" in str(lines)
    # Existing reports keep their original publication set and metrics.
    async with sessions() as session, session.begin():
        row = await session.get(Submission, ids[0])
        row.status = SubmissionStatus.failed
    again = await reports.get(cid, report.id)
    assert again.entries == result.entries
    await reports.generate(report.id)
    assert len(seen) == 1
    newer, _ = await reports.create(cid)
    assert newer.id != report.id and newer.published_count == 5
    assert (await reports.list_reports(cid))[0].id == newer.id
    async with sessions() as session:
        row = await session.get(Submission, ids[1])
        assert row.vk_send_receipt_post_id == 4


async def test_only_confirmed_published_posts_and_deduplication(sessions):
    cid, _, ids = await seed(sessions, 3)
    async with sessions() as session, session.begin():
        second = await session.get(Submission, ids[1])
        other = await session.get(Community, second.community_id)
        other.vk_group_id = 100
        second.vk_published_post_id = 1000
        third = await session.get(Submission, ids[2])
        third.status = SubmissionStatus.submitted
    reports, seen = service(sessions, 300)
    row, _ = await reports.create(cid)
    assert row.published_count == 1 and row.duplicates_omitted == 1
    await reports.generate(row.id)
    assert len(seen) == 1 and seen[0]["posts"] == ["-100_1000"]


async def test_unavailable_token_or_vk_never_becomes_zero(sessions):
    cid, _, _ = await seed(sessions, 1)
    reports, seen = service(sessions, 300, error=True)
    row, _ = await reports.create(cid)
    await reports.generate(row.id)
    result = await reports.get(cid, row.id)
    assert result.state == "ready" and result.unavailable_count == 1 and result.lt300_count == 0
    assert result.entries[0].reason == "vk_unavailable" and TOKEN not in result.model_dump_json()

    class Unavailable:
        async def get_token(self, account_id):
            raise VKCredentialUnavailableError("credential", "fixed")

    reports.tokens = Unavailable()
    row, _ = await reports.create(cid)
    await reports.generate(row.id)
    result = await reports.get(cid, row.id)
    assert result.entries[0].reason == "credentials_unavailable" and len(seen) == 1


async def test_batches_are_at_most_100_and_timeout_keeps_partial_data(sessions, monkeypatch):
    cid, _, _ = await seed(sessions, 101)
    reports, seen = service(sessions, 300, delay_after=1)
    monkeypatch.setattr("dropgrid.reports.service.COLLECTION_TIMEOUT", 0.1)
    row, _ = await reports.create(cid)
    await reports.generate(row.id)
    result = await reports.get(cid, row.id)
    assert result.state == "ready" and result.gte300_count == 100 and result.unavailable_count == 1
    assert len(seen) == 2 and len(seen[0]["posts"][0].split(",")) == 100
    assert any(e.reason == "timeout" for e in result.entries)


async def test_interrupted_job_expires_and_wrong_campaign_is_hidden(sessions):
    cid, _, _ = await seed(sessions, 1)
    reports, seen = service(sessions, 300)
    row, _ = await reports.create(cid)
    with pytest.raises(ConflictError):
        export_csv(row, "all")
    with pytest.raises(NotFoundError):
        await reports.get(uuid4(), row.id)
    async with sessions() as session, session.begin():
        saved = await session.get(CampaignReport, row.id)
        saved.created_at = utcnow() - timedelta(minutes=3)
    expired = await reports.get(cid, row.id)
    assert expired.state == "failed" and expired.error_code == "collection_interrupted"
    replacement, new = await reports.create(cid)
    assert new and replacement.id != row.id
    assert not seen


@pytest.mark.parametrize("bad", [True, -1, "300"])
async def test_invalid_view_values_are_not_coerced(sessions, bad):
    cid, _, _ = await seed(sessions, 1)
    reports, _ = service(sessions, bad)
    row, _ = await reports.create(cid)
    await reports.generate(row.id)
    report = await reports.get(cid, row.id)
    assert report.unavailable_count == 1 and report.gte300_count == report.lt300_count == 0


async def test_routes_create_history_and_csv(client, sessions, monkeypatch):
    cid, _, _ = await seed(sessions, 1)

    async def collect(self, entries):
        for e in entries:
            e.update(views=300, bucket="gte300", reason=None, checked_at=utcnow().isoformat())

    monkeypatch.setattr(CampaignReports, "_collect", collect)
    response = await client.post(f"/api/v1/campaigns/{cid}/reports")
    assert response.status_code == 202
    identity = response.json()["id"]
    result = await client.get(f"/api/v1/campaigns/{cid}/reports/{identity}")
    assert result.json()["gte300_count"] == 1
    history = await client.get(f"/api/v1/campaigns/{cid}/reports")
    assert history.json()[0]["id"] == identity
    download = await client.get(
        f"/api/v1/campaigns/{cid}/reports/{identity}/export.csv?bucket=gte300"
    )
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert "300 и больше" in download.content.decode("utf-8-sig")
    assert (await client.get(f"/api/v1/campaigns/{uuid4()}/reports/{identity}")).status_code == 404


async def test_concurrent_creation_joins_one_job(sessions):
    cid, _, _ = await seed(sessions, 1)
    reports, _ = service(sessions, 300)
    first, second = await asyncio.gather(reports.create(cid), reports.create(cid))
    assert first[0].id == second[0].id
    assert sorted([first[1], second[1]]) == [False, True]


async def test_missing_publication_identity_and_account_never_use_suggestion_id(sessions):
    cid, _, ids = await seed(sessions, 3)
    async with sessions() as session, session.begin():
        row = await session.get(Submission, ids[0])
        row.vk_published_post_id = None
        row = await session.get(Submission, ids[1])
        row.account_id = None
    reports, seen = service(sessions, 0)
    report, _ = await reports.create(cid)
    await reports.generate(report.id)
    result = await reports.get(cid, report.id)
    assert result.lt300_count == 1 and result.unavailable_count == 2
    assert {e.reason for e in result.entries} == {
        None,
        "identity_missing",
        "credentials_unavailable",
    }
    assert seen[0]["posts"] == ["-102_1002"]


async def test_report_context_forbids_vk_writes_even_when_enabled(sessions):
    from dropgrid.integrations.vk.read_only import preparation_read_only

    cid, aid, _ = await seed(sessions, 1)
    reports, seen = service(sessions, 300)

    async def accidental_write(*args, **kwargs):
        await reports.client.call(
            "wall.post",
            access_token=TOKEN,
            account_id=aid,
            params={"owner_id": -100, "message": "never sent"},
        )

    reports.client.get_published_views = accidental_write
    report, _ = await reports.create(cid)
    await reports.generate(report.id)
    result = await reports.get(cid, report.id)
    assert result.unavailable_count == 1 and not seen
    assert preparation_read_only.get() is False


async def test_custom_ranges_boundaries_totals_and_exports_are_saved(sessions):
    from dropgrid.reports.schemas import ReportOptions

    cid, _, _ = await seed(sessions, 7)
    reports, _ = service(sessions, [0, 59, 60, 249, 250, 251, "missing"])
    row, _ = await reports.create(cid, ReportOptions(min_views=60, threshold=250))
    with pytest.raises(ConflictError, match="different view ranges"):
        await reports.create(cid)
    await reports.generate(row.id)
    result = await reports.get(cid, row.id)
    assert (result.min_views, result.threshold) == (60, 250)
    assert (result.lt300_count, result.gte300_count, result.excluded_count) == (2, 2, 2)
    assert result.unavailable_count == 1 and result.total_views == 810
    assert [e.views for e in result.entries if e.bucket == "lt300"] == [249, 60]
    assert [e.views for e in result.entries if e.bucket == "gte300"] == [251, 250]
    for bucket, expected in [
        ("all", {"60", "249", "250", "251", ""}),
        ("lt300", {"60", "249"}),
        ("gte300", {"250", "251"}),
    ]:
        rows = list(
            csv.reader(io.StringIO(export_csv(result, bucket).decode("utf-8-sig")), delimiter=";")
        )
        assert {r[6] for r in rows[1:]} == expected
    assert (await reports.list_reports(cid))[0].threshold == 250
    newer, _ = await reports.create(cid)
    assert newer.threshold == 300 and newer.min_views == 0
    assert (await reports.get(cid, row.id)).model_dump() == result.model_dump()


@pytest.mark.parametrize(
    "minimum,threshold",
    [(-1, 250), (60, 60), (250, 60), (0, 0), (1.5, 250), (True, 250), (0, 2147483648)],
)
async def test_report_range_validation(client, sessions, minimum, threshold):
    cid, _, _ = await seed(sessions, 1)
    response = await client.post(
        f"/api/v1/campaigns/{cid}/reports", json={"min_views": minimum, "threshold": threshold}
    )
    assert response.status_code == 422


async def test_route_accepts_custom_report_ranges(client, sessions, monkeypatch):
    cid, _, _ = await seed(sessions, 1)

    async def collect(self, entries):
        for entry in entries:
            entry.update(views=250, reason=None, checked_at=utcnow().isoformat())

    monkeypatch.setattr(CampaignReports, "_collect", collect)
    response = await client.post(
        f"/api/v1/campaigns/{cid}/reports", json={"min_views": 60, "threshold": 250}
    )
    assert response.status_code == 202
    detail = await client.get(f"/api/v1/campaigns/{cid}/reports/{response.json()['id']}")
    assert detail.json()["threshold"] == 250 and detail.json()["gte300_count"] == 1
