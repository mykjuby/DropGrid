"""Database-only views for campaign preparation; no VK dependencies or network calls."""

import re
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from dropgrid.api.schemas import (
    CampaignRead,
    CampaignStats,
    CampaignSummary,
    CategoryCount,
    CommunityRead,
    DashboardRead,
    GridCommunityPage,
    GridCommunityRead,
    GridDetail,
    GridRead,
    GridSummary,
    PublishedResult,
    SubmissionPage,
    SubmissionRead,
)
from dropgrid.db.models import (
    Account,
    Campaign,
    Community,
    Grid,
    GridCommunity,
    MediaAsset,
    Submission,
)
from dropgrid.domain.enums import CampaignStatus, SubmissionStatus
from dropgrid.services.catalog import get_entity


async def grid_categories(session: AsyncSession, grid_id: UUID) -> list[CategoryCount]:
    rows = await session.execute(
        select(GridCommunity.category, func.count())
        .where(GridCommunity.grid_id == grid_id)
        .group_by(GridCommunity.category)
        .order_by(GridCommunity.category.asc().nulls_last())
    )
    return [CategoryCount(category=category, count=count) for category, count in rows]


async def grid_list(session: AsyncSession, limit: int, offset: int) -> list[GridSummary]:
    counts = (
        select(
            GridCommunity.grid_id,
            func.count().label("communities"),
            func.count(func.distinct(GridCommunity.category)).label("categories"),
        )
        .group_by(GridCommunity.grid_id)
        .subquery()
    )
    rows = await session.execute(
        select(Grid, func.coalesce(counts.c.communities, 0), func.coalesce(counts.c.categories, 0))
        .outerjoin(counts, Grid.id == counts.c.grid_id)
        .where(Grid.deleted_at.is_(None))
        .order_by(Grid.created_at.desc(), Grid.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        GridSummary(
            **GridRead.model_validate(grid).model_dump(),
            community_count=count,
            category_count=categories,
        )
        for grid, count, categories in rows
    ]


async def grid_members(
    session: AsyncSession, grid_id: UUID, page: int, page_size: int
) -> GridCommunityPage:
    await get_entity(session, Grid, grid_id, include_deleted=True)
    total = await session.scalar(
        select(func.count()).select_from(GridCommunity).where(GridCommunity.grid_id == grid_id)
    )
    rows = await session.execute(
        select(Community, GridCommunity)
        .join(GridCommunity)
        .where(GridCommunity.grid_id == grid_id)
        .order_by(Community.domain, Community.id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    items = [
        GridCommunityRead.model_validate(community).model_copy(
            update={
                "category": relation.category,
                "comment": relation.comment,
                "content_hint": relation.content_hint,
            }
        )
        for community, relation in rows
    ]
    return GridCommunityPage(items=items, total=total or 0, page=page, page_size=page_size)


async def grid_detail(session: AsyncSession, grid_id: UUID, limit: int, offset: int) -> GridDetail:
    grid = await get_entity(session, Grid, grid_id, include_deleted=True)
    # The detail embeds a bounded first/selected slice for compatibility; UI uses the page endpoint.
    rows = await session.execute(
        select(Community, GridCommunity)
        .join(GridCommunity)
        .where(GridCommunity.grid_id == grid_id)
        .order_by(Community.domain, Community.id)
        .limit(limit)
        .offset(offset)
    )
    categories = await grid_categories(session, grid_id)
    return GridDetail(
        **GridRead.model_validate(grid).model_dump(),
        deleted_at=grid.deleted_at,
        communities=[
            GridCommunityRead.model_validate(c).model_copy(
                update={
                    "category": relation.category,
                    "comment": relation.comment,
                    "content_hint": relation.content_hint,
                }
            )
            for c, relation in rows
        ],
        community_count=sum(c.count for c in categories),
        categories=categories,
    )


async def campaign_list(
    session: AsyncSession, limit: int, offset: int, campaign_id: UUID | None = None
) -> list[CampaignSummary]:
    members = (
        select(GridCommunity.grid_id, func.count().label("count"))
        .group_by(GridCommunity.grid_id)
        .subquery()
    )
    submissions = (
        select(Submission.campaign_id, func.count().label("count"))
        .group_by(Submission.campaign_id)
        .subquery()
    )
    query = (
        select(
            Campaign,
            Grid.name,
            func.coalesce(members.c.count, 0),
            func.coalesce(submissions.c.count, 0),
        )
        .join(Grid, Grid.id == Campaign.grid_id)
        .outerjoin(members, members.c.grid_id == Campaign.grid_id)
        .outerjoin(submissions, submissions.c.campaign_id == Campaign.id)
        .where(Campaign.deleted_at.is_(None))
        .order_by(Campaign.created_at.desc(), Campaign.id)
        .limit(limit)
        .offset(offset)
    )
    if campaign_id is not None:
        query = query.where(Campaign.id == campaign_id)
    rows = await session.execute(query)
    return [
        CampaignSummary(
            **CampaignRead.model_validate(c).model_dump(),
            grid_name=name,
            community_count=members_count,
            submission_count=submission_count,
        )
        for c, name, members_count, submission_count in rows
    ]


async def dashboard(session: AsyncSession) -> DashboardRead:
    # One statement for catalog counts, one grouped status query, one recent-campaign query.
    counts_row = (
        await session.execute(
            select(
                select(func.count()).select_from(Account).scalar_subquery(),
                select(func.count()).select_from(Community).scalar_subquery(),
                select(func.count())
                .select_from(Grid)
                .where(Grid.deleted_at.is_(None))
                .scalar_subquery(),
                select(func.count())
                .select_from(Campaign)
                .where(Campaign.deleted_at.is_(None))
                .scalar_subquery(),
            )
        )
    ).one()
    statuses = dict.fromkeys(CampaignStatus, 0)
    for status, count in await session.execute(
        select(Campaign.status, func.count())
        .where(Campaign.deleted_at.is_(None))
        .group_by(Campaign.status)
    ):
        statuses[status] = count
    return DashboardRead(
        counts=dict(
            zip(("accounts", "communities", "grids", "campaigns"), counts_row, strict=True)
        ),
        campaign_statuses=statuses,
        recent_campaigns=await campaign_list(session, 8, 0),
    )


SEND_REVIEW_CODES = frozenset({"suggestion_readback_exhausted", "wall_post_outcome_unknown"})


async def campaign_stats(session: AsyncSession, campaign_id: UUID) -> CampaignStats:
    await get_entity(session, Campaign, campaign_id)
    statuses = dict.fromkeys(SubmissionStatus, 0)
    for status, count in await session.execute(
        select(Submission.status, func.count())
        .where(Submission.campaign_id == campaign_id)
        .group_by(Submission.status)
    ):
        statuses[status] = count
    assigned, unique, receipts, confirmed, needs_review = (
        await session.execute(
            select(
                func.count(Submission.media_asset_id),
                func.count(func.distinct(Submission.media_asset_id)),
                func.count(Submission.vk_send_receipt_post_id),
                func.count().filter(
                    or_(
                        Submission.submitted_at.is_not(None),
                        Submission.status.in_(
                            [SubmissionStatus.submitted, SubmissionStatus.published]
                        ),
                    )
                ),
                func.count().filter(
                    Submission.status == SubmissionStatus.sending,
                    Submission.error_code.in_(SEND_REVIEW_CODES),
                ),
            ).where(Submission.campaign_id == campaign_id)
        )
    ).one()
    return CampaignStats(
        total=sum(statuses.values()),
        statuses=statuses,
        media_assigned=assigned,
        media_unique=unique,
        vk_receipts=receipts,
        send_confirmed=confirmed,
        send_verification_required=needs_review,
    )


def safe_result(code: str | None, message: str | None) -> tuple[str | None, str | None]:
    """Expose known local categories; never return arbitrary stored error messages."""
    messages = {
        "published_audio_unverified": "Публикация найдена, но VK не подтверждает исходный трек.",
        "photo_upload_invalid_response": "VK не подтвердил загрузку фото. Пост не отправлен.",
        "photo_upload_retry": "Сбой загрузки фото в VK. Ожидается повторная попытка.",
        "send_preflight_failed": "Не удалось подготовить отправку. Пост не отправлен.",
        "suggestion_access_denied": "VK не разрешил предложку этому аккаунту. Пост не отправлен.",
        "community_join_failed": "VK не подтвердил подписку на группу. Пост не отправлен.",
        "wall_post_outcome_unknown": "Результат отправки неизвестен. Повторять пост нельзя.",
        "suggestion_readback_exhausted": (
            "VK вернул ID поста, но проверить содержимое не удалось. "
            "Автоматическая проверка завершена; нужна ручная проверка. "
            "Повторно отправлять пост нельзя."
        ),
    }
    if code is not None and code in messages:
        return code, messages[code]
    if code and (match := re.fullmatch(r"vk_(error|rejected)_(\d{1,6})", code)):
        return code, f"VK вернул ошибку {match[2]}."
    safe_code = (code if re.fullmatch(r"\d{1,6}", code) else "ERROR") if code else None
    return safe_code, "Submission failed; details withheld." if code or message else None


async def submission_list(
    session: AsyncSession,
    campaign_id: UUID,
    page: int,
    page_size: int,
    status: SubmissionStatus | None,
    category: str | None,
) -> SubmissionPage:
    campaign = await get_entity(session, Campaign, campaign_id)
    query = (
        select(Submission, Community, GridCommunity.category, Account.name, MediaAsset.id)
        .join(Community, Community.id == Submission.community_id)
        .join(
            GridCommunity,
            (GridCommunity.community_id == Submission.community_id)
            & (GridCommunity.grid_id == campaign.grid_id),
        )
        .outerjoin(Account, Account.id == Submission.account_id)
        .outerjoin(MediaAsset, MediaAsset.id == Submission.media_asset_id)
        .where(Submission.campaign_id == campaign_id)
    )
    if status is not None:
        query = query.where(Submission.status == status)
    if category is not None:
        query = (
            query.where(GridCommunity.category == category)
            if category
            else query.where(GridCommunity.category.is_(None))
        )
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.execute(
        query.order_by(Community.domain, Submission.id)
        .limit(page_size)
        .offset((page - 1) * page_size)
    )
    items = []
    for submission, community, grid_category, account_name, media_id in rows:
        code, message = safe_result(submission.error_code, submission.error_message)
        url = submission.published_post_url
        if url and not re.fullmatch(r"https://(?:vk\.com|vk\.ru)/wall-?\d+_\d+", url):
            url = None
        items.append(
            SubmissionRead(
                id=submission.id,
                community=CommunityRead.model_validate(community).model_copy(
                    update={"category": grid_category}
                ),
                category=grid_category,
                account_id=submission.account_id,
                account_name=account_name,
                media_asset_id=media_id,
                media_label=f"Asset {media_id}" if media_id else None,
                status=submission.status,
                attempt_count=submission.attempt_count,
                error_code=code,
                error_message=message,
                published_post_url=url,
                published_at=submission.published_at,
            )
        )
    return SubmissionPage(items=items, total=total or 0, page=page, page_size=page_size)


async def published_results(
    session: AsyncSession, campaign_id: UUID, limit: int, offset: int
) -> list[PublishedResult]:
    campaign = await get_entity(session, Campaign, campaign_id)
    rows = await session.execute(
        select(Submission, Community, GridCommunity.category)
        .join(Community, Community.id == Submission.community_id)
        .outerjoin(
            GridCommunity,
            (GridCommunity.community_id == Community.id)
            & (GridCommunity.grid_id == campaign.grid_id),
        )
        .where(
            Submission.campaign_id == campaign_id, Submission.status == SubmissionStatus.published
        )
        .order_by(Submission.published_at.desc(), Submission.id)
        .limit(limit)
        .offset(offset)
    )
    return [
        PublishedResult(
            community=CommunityRead.model_validate(c),
            category=category,
            published_post_url=s.published_post_url,
            published_at=s.published_at,
        )
        for s, c, category in rows
        if s.published_at
        and s.published_post_url
        and re.fullmatch(r"https://vk\.com/wall-\d+_\d+", s.published_post_url)
    ]
