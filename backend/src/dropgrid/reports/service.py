"""Immutable campaign snapshots. Network work is bounded and strictly read-only."""

import asyncio
import csv
import io
import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dropgrid.db.models import Campaign, CampaignReport, Community, Submission, utcnow
from dropgrid.domain.enums import SubmissionStatus
from dropgrid.integrations.vk.client import VKClient
from dropgrid.integrations.vk.credentials import TokenProvider
from dropgrid.integrations.vk.errors import VKError
from dropgrid.integrations.vk.read_only import preparation_read_only
from dropgrid.reports.schemas import Bucket, ReportEntry, ReportOptions, ReportRead, ReportSummary
from dropgrid.services.catalog import ConflictError, NotFoundError

logger = logging.getLogger(__name__)
COLLECTION_TIMEOUT = 60
STALE_AFTER = timedelta(seconds=120)
REASONS = {
    "not_checked": "Ещё не проверено",
    "identity_missing": "Нет подтверждённого ID публикации",
    "credentials_unavailable": "Аккаунт недоступен",
    "post_unavailable": "Пост недоступен",
    "views_unavailable": "VK не вернул просмотры",
    "vk_unavailable": "VK недоступен",
    "timeout": "Истекло время сбора",
    "interrupted": "Сбор прерван",
}


def public_report(row: CampaignReport) -> ReportRead:
    # Explicit model fields exclude internal account IDs and all unrecognized data.
    entries = [ReportEntry.model_validate(entry) for entry in row.entries]
    for entry in entries:
        if entry.views is not None:
            entry.bucket = (
                "excluded"
                if entry.views < row.min_views
                else "gte300"
                if entry.views >= row.view_threshold
                else "lt300"
            )
    entries.sort(
        key=lambda e: (
            {"gte300": 0, "lt300": 1, "unavailable": 2, "excluded": 3}[e.bucket],
            -(e.views or 0),
            e.community_domain,
        )
    )
    return ReportRead(
        id=row.id,
        campaign_id=row.campaign_id,
        campaign_name=row.campaign_name,
        state=cast(Literal["collecting", "ready", "failed"], row.state),
        created_at=row.created_at,
        finished_at=row.finished_at,
        error_code=row.error_code,
        threshold=row.view_threshold,
        min_views=row.min_views,
        excluded_count=sum(e.bucket == "excluded" for e in entries),
        published_count=len(entries),
        gte300_count=sum(e.bucket == "gte300" for e in entries),
        lt300_count=sum(e.bucket == "lt300" for e in entries),
        unavailable_count=sum(e.bucket == "unavailable" for e in entries),
        total_views=sum(e.views for e in entries if e.views is not None and e.bucket != "excluded"),
        duplicates_omitted=row.duplicates_omitted,
        entries=entries,
    )


def expire(row: CampaignReport) -> None:
    if row.state == "collecting" and row.created_at < utcnow() - STALE_AFTER:
        row.state = "failed"
        row.finished_at = utcnow()
        row.error_code = "collection_interrupted"


class CampaignReports:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], client: VKClient, tokens: TokenProvider
    ) -> None:
        self.sessions, self.client, self.tokens = sessions, client, tokens

    async def create(
        self, campaign_id: UUID, options: ReportOptions | None = None
    ) -> tuple[ReportRead, bool]:
        options = options or ReportOptions()
        async with self.sessions() as session, session.begin():
            campaign = await session.get(Campaign, campaign_id, with_for_update=True)
            if campaign is None or campaign.deleted_at is not None:
                raise NotFoundError("Campaign not found")
            active = await session.scalar(
                select(CampaignReport)
                .where(
                    CampaignReport.campaign_id == campaign_id, CampaignReport.state == "collecting"
                )
                .with_for_update()
            )
            if active:
                expire(active)
                if active.state == "collecting":
                    if (active.min_views, active.view_threshold) != (
                        options.min_views,
                        options.threshold,
                    ):
                        raise ConflictError(
                            "A report with different view ranges is already collecting"
                        )
                    return public_report(active), False
                await session.flush()
            sources = (
                await session.execute(
                    select(Submission, Community)
                    .join(Community)
                    .where(
                        Submission.campaign_id == campaign_id,
                        Submission.status == SubmissionStatus.published,
                    )
                    .order_by(Submission.account_id.is_(None), Community.domain, Submission.id)
                    .limit(5001)
                )
            ).all()
            if len(sources) > 5000:
                raise ConflictError("Campaign report is too large")
            seen: set[tuple[int, int]] = set()
            entries: list[dict[str, Any]] = []
            duplicates = 0
            for sub, community in sources:
                group, post = community.vk_group_id, sub.vk_published_post_id
                valid = bool(group and group > 0 and post and post > 0)
                if valid:
                    assert group is not None and post is not None
                    key = (-group, post)
                    if key in seen:
                        duplicates += 1
                        continue
                    seen.add(key)
                entry = ReportEntry(
                    community_name=community.name or community.domain,
                    community_domain=community.domain,
                    post_url=f"https://vk.com/wall-{group}_{post}" if valid else None,
                    published_at=sub.published_at,
                    reason="not_checked" if valid else "identity_missing",
                    track_warning=sub.error_code == "published_audio_unverified",
                ).model_dump(mode="json")
                entry.update(
                    _account_id=str(sub.account_id) if sub.account_id else None,
                    _owner_id=-group if group else None,
                    _post_id=post,
                )
                entries.append(entry)
            row = CampaignReport(
                campaign_id=campaign.id,
                campaign_name=campaign.name,
                min_views=options.min_views,
                view_threshold=options.threshold,
                entries=entries,
                duplicates_omitted=duplicates,
            )
            session.add(row)
            await session.flush()
            return public_report(row), True

    async def get(self, campaign_id: UUID, report_id: UUID) -> ReportRead:
        async with self.sessions() as session, session.begin():
            row = await session.get(CampaignReport, report_id, with_for_update=True)
            if row is None or row.campaign_id != campaign_id:
                raise NotFoundError("Report not found")
            expire(row)
            return public_report(row)

    async def list_reports(self, campaign_id: UUID) -> list[ReportSummary]:
        async with self.sessions() as session, session.begin():
            if await session.get(Campaign, campaign_id) is None:
                raise NotFoundError("Campaign not found")
            rows = (
                await session.scalars(
                    select(CampaignReport)
                    .where(CampaignReport.campaign_id == campaign_id)
                    .order_by(CampaignReport.created_at.desc(), CampaignReport.id.desc())
                    .limit(20)
                )
            ).all()
            for row in rows:
                expire(row)
            return [ReportSummary.model_validate(public_report(row).model_dump()) for row in rows]

    async def generate(self, report_id: UUID) -> None:
        async with self.sessions() as session, session.begin():
            row = await session.get(CampaignReport, report_id, with_for_update=True)
            if row is None or row.state != "collecting" or row.started_at is not None:
                return
            expire(row)
            if row.state != "collecting":
                return
            row.started_at = utcnow()
            entries = [dict(e) for e in row.entries]
        state, failure = "ready", None
        boundary = preparation_read_only.set(True)
        try:
            async with asyncio.timeout(COLLECTION_TIMEOUT):
                await self._collect(entries)
        except TimeoutError:
            for entry in entries:
                if entry["reason"] == "not_checked":
                    entry["reason"] = "timeout"
        except Exception:
            # Never serialize third-party exceptions or raw response payloads.
            logger.warning("Campaign report collection failed")
            state, failure = "failed", "collection_failed"
        finally:
            preparation_read_only.reset(boundary)
        async with self.sessions() as session, session.begin():
            row = await session.get(CampaignReport, report_id, with_for_update=True)
            if row is None or row.state != "collecting":
                return
            row.entries = [{k: v for k, v in e.items() if not k.startswith("_")} for e in entries]
            row.state, row.error_code, row.finished_at = state, failure, utcnow()

    async def _collect(self, entries: list[dict[str, Any]]) -> None:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for entry in entries:
            if entry["reason"] != "not_checked":
                continue
            if not entry["_account_id"]:
                entry["reason"] = "credentials_unavailable"
            else:
                groups[entry["_account_id"]].append(entry)
        for account, own in groups.items():
            aid = UUID(account)
            try:
                token = await self.tokens.get_token(aid)
            except VKError:
                for entry in own:
                    entry["reason"] = "credentials_unavailable"
                continue
            for start in range(0, len(own), 100):
                chunk = own[start : start + 100]
                try:
                    posts = await self.client.get_published_views(
                        [(e["_owner_id"], e["_post_id"]) for e in chunk],
                        access_token=token,
                        account_id=aid,
                    )
                except VKError:
                    for entry in chunk:
                        entry["reason"] = "vk_unavailable"
                        entry["checked_at"] = utcnow().isoformat()
                    continue
                checked = utcnow().isoformat()
                for entry in chunk:
                    entry["checked_at"] = checked
                    post = posts.get((entry["_owner_id"], entry["_post_id"]))
                    if post is None or post.is_deleted or post.post_type != "post":
                        entry["reason"] = "post_unavailable"
                    elif post.views is None:
                        entry["reason"] = "views_unavailable"
                    else:
                        entry["views"] = post.views.count
                        entry["reason"] = None


def csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")) or text.startswith(
        ("\t", "\r", "\n")
    ):
        return "'" + text
    return text


def export_csv(report: ReportRead, bucket: Bucket | Literal["all"]) -> bytes:
    if report.state != "ready":
        raise ConflictError("Report is not ready")
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(
        [
            "Кампания",
            "Список",
            "Сообщество",
            "Домен",
            "Публикация",
            "Дата публикации (UTC)",
            "Просмотры",
            "Дата замера (UTC)",
            "Трек",
            "Примечание",
        ]
    )
    labels = {
        "gte300": f"{report.threshold} и больше",
        "lt300": (
            f"Меньше {report.threshold}"
            if report.min_views == 0
            else f"От {report.min_views} до {report.threshold - 1}"
        ),
        "unavailable": "Нет данных",
    }
    for entry in report.entries:
        if entry.bucket == "excluded" or (bucket != "all" and entry.bucket != bucket):
            continue
        writer.writerow(
            [
                csv_cell(v)
                for v in [
                    report.campaign_name,
                    labels[entry.bucket],
                    entry.community_name,
                    entry.community_domain,
                    entry.post_url,
                    entry.published_at.isoformat() if entry.published_at else None,
                    entry.views,
                    entry.checked_at.isoformat() if entry.checked_at else None,
                    "Есть предупреждение"
                    if entry.track_warning
                    else "Без зафиксированного предупреждения",
                    REASONS.get(entry.reason or "", ""),
                ]
            ]
        )
    return output.getvalue().encode("utf-8-sig")
