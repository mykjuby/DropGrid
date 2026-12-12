import pytest
from sqlalchemy import select
from test_community_discovery import fixture

from dropgrid.db.models import CommunityDiscoveryCandidate as Candidate
from dropgrid.discovery.inspection import record_inspection, suggestion_access
from dropgrid.discovery.scoring import commercial_community, query_candidate_budget
from dropgrid.discovery.service import RunInput
from dropgrid.integrations.vk.models import VKCommunity
from dropgrid.services.catalog import ConflictError


def test_fair_budget_and_strong_commercial_names():
    used = 0
    allocations = []
    for remaining in range(12, 0, -1):
        quota = query_candidate_budget(30, used, remaining)
        allocations.append(quota)
        used += quota
    assert used == 30 and max(allocations) <= 3 and min(allocations) >= 2
    assert commercial_community("BMW | Официальный дилер")
    assert commercial_community("Авторазбор BMW")
    assert not commercial_community("BMW E60 Club")


@pytest.mark.integration
@pytest.mark.parametrize(
    "flag,expected", [(1, None), (0, "suggestions_unavailable"), (None, "suggestions_unverified")]
)
async def test_discovery_requires_explicit_suggestion_access(sessions, tmp_path, flag, expected):
    service, gid, aid, _, _, methods = await fixture(sessions, tmp_path)
    original = service.client.describe_community

    async def describe(*args, **kwargs):
        group = await original(*args, **kwargs)
        return group.model_copy(update={"can_suggest": flag})

    service.client.describe_community = describe
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db:
        good = await db.scalar(select(Candidate).where(Candidate.vk_group_id == 200))
        assert good.reason["suggestion_access"]["can_suggest"] == flag
        if expected:
            assert good.status == "unavailable" and good.reason["filter"] == expected
        else:
            assert good.status == "new"
    assert not any(m in {"wall.post", "groups.join"} or m.startswith("photos.") for m in methods)
    await service.client.aclose()


@pytest.mark.integration
async def test_assistant_inspection_keeps_human_labels_separate(sessions, tmp_path):
    service, gid, aid, _, _, _ = await fixture(sessions, tmp_path)
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db, db.begin():
        row = await db.scalar(select(Candidate).where(Candidate.vk_group_id == 200))
        access = suggestion_access(VKCommunity(id=200, can_suggest=1), aid)
        await record_inspection(db, row.id, "approved", "Active themed community", access)
        assert row.reason["inspection"]["source"] == "codex" and row.human_status is None
        assert row.status == "new" and row.approved_community_id is None
        with pytest.raises(ConflictError):
            await record_inspection(
                db, row.id, "approved", "Unavailable", suggestion_access(VKCommunity(id=200), aid)
            )
        await record_inspection(db, row.id, "rejected", "Commercial shop", access)
        assert row.status == "unavailable" and row.human_status is None
        row.human_status = "approved"
        with pytest.raises(ConflictError, match="operator"):
            await record_inspection(db, row.id, "rejected", "Do not overwrite", access)
    await service.client.aclose()


@pytest.mark.integration
async def test_search_reserves_slots_for_other_topics(sessions, tmp_path):
    from dropgrid.db.models import CommunityDiscoveryEvidence as Evidence
    from dropgrid.db.models import CommunityDiscoveryRun as Run

    service, gid, aid, _, _, _ = await fixture(sessions, tmp_path, bound=2)
    result = await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    async with sessions() as db, db.begin():
        run = await db.get(Run, result["id"])
        queries = run.queries[:2]
        queries[1] = {**queries[1], "topic": "Honda Accord"}
        run.queries = queries
    await service.tick()
    async with sessions() as db:
        first = (await db.scalars(select(Evidence).where(Evidence.run_id == result["id"]))).all()
        assert len(first) == 1
    await service.tick()
    async with sessions() as db:
        both = (await db.scalars(select(Evidence).where(Evidence.run_id == result["id"]))).all()
        assert len(both) == 2
    await service.client.aclose()


@pytest.mark.integration
async def test_operator_can_restore_assistant_rejection(client, sessions, tmp_path):
    service, gid, aid, _, rid, _ = await fixture(sessions, tmp_path)
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db, db.begin():
        row = await db.scalar(select(Candidate).where(Candidate.vk_group_id == 200))
        cid = row.id
        await record_inspection(
            db,
            cid,
            "rejected",
            "Inspection note",
            suggestion_access(VKCommunity(id=200, can_suggest=1), aid),
        )
    rejected = await client.get(
        f"/api/v1/discovery/candidates?grid_id={gid}&status=inspection_rejected"
    )
    assert [r["id"] for r in rejected.json()["items"]] == [str(cid)]
    assert rejected.json()["counters"]["inspection_rejected"] == 1
    response = await client.post(
        f"/api/v1/discovery/candidates/{cid}/decision",
        json={"action": "restore", "reviewer_id": str(rid)},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "new" and response.json()["human_status"] is None
    assert "inspection" not in response.json()["reason"]
    assert response.json()["reason"]["inspection_history"][0]["note"] == "Inspection note"
    await service.client.aclose()


@pytest.mark.integration
async def test_reinspection_rejection_stays_suppressed(sessions, tmp_path):
    service, gid, aid, _, _, _ = await fixture(sessions, tmp_path)
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db, db.begin():
        row = await db.scalar(select(Candidate).where(Candidate.vk_group_id == 200))
        cid = row.id
        await record_inspection(
            db,
            cid,
            "rejected",
            "Commercial catalog",
            suggestion_access(VKCommunity(id=200, can_suggest=1), aid),
        )
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db:
        row = await db.get(Candidate, cid)
        assert row.status == "unavailable"
        assert row.reason["inspection"]["note"] == "Commercial catalog"
        assert row.human_status is None
    await service.client.aclose()


@pytest.mark.integration
async def test_uncertain_inspection_survives_read_only_reanalysis(sessions, tmp_path):
    service, gid, aid, _, _, _ = await fixture(sessions, tmp_path)
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db, db.begin():
        row = await db.scalar(select(Candidate).where(Candidate.vk_group_id == 200))
        cid = row.id
        await record_inspection(
            db,
            cid,
            "uncertain",
            "Technical forum, inspect format",
            suggestion_access(VKCommunity(id=200, can_suggest=1), aid),
        )
    await service.enqueue(RunInput(grid_id=gid, account_id=aid))
    for _ in range(7):
        await service.tick()
    async with sessions() as db:
        row = await db.get(Candidate, cid)
        assert row.reason["inspection"]["note"] == "Technical forum, inspect format"
        assert row.human_status is None
    await service.client.aclose()
