"""Read-only normalized activity view; never starts worker operations."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dropgrid.api.dependencies import Session
from dropgrid.db.models import (
    Account,
    Campaign,
    CampaignPreparationJob,
    Community,
    CommunityDiscoveryRun,
    MediaPreparationJob,
    PhotoOperationJob,
    ReferenceSyncJob,
    Submission,
    utcnow,
)
from dropgrid.services.workflow import SEND_REVIEW_CODES, safe_result

router = APIRouter(prefix="/api/v1")
STAGES = {
    "queued": "В очереди",
    "reading_wall": "Читаем стену",
    "downloading": "Скачиваем фото",
    "embedding": "Строим визуальные признаки",
    "finalizing": "Классифицируем и сохраняем",
    "archive_seek": "Ищем границы архива",
    "archive_scan": "Индексируем посты",
    "pixabay_search": "Ищем фото в Pixabay",
    "materializing": "Подготавливаем изображения",
    "own_archive": "Подбираем собственный архив",
    "pinterest_search": "Ищем публичные Pins",
    "pinterest_materializing": "Скачиваем и изучаем Pins",
    "category_materializing": "Готовим выбранные фото других групп",
    "category_shortlist": "Сравниваем фото других сообществ",
    "ranking": "Ранжируем по стилю",
    "running": "Выполняется",
    "ready": "Готово",
    "failed": "Не завершено",
    "sending": "Отправка",
    "submitted": "Ожидаем публикацию",
    "published": "Публикация найдена",
    "transient": "Ожидает следующей попытки",
    "pending": "В очереди",
}
LABELS = {
    "reference": "Изучение постов",
    "archive": "Индексация архива",
    "preview": "Сравнение фото",
    "media": "Подготовка медиа",
    "sending": "Отправка кампании",
    "monitoring": "Проверка публикации",
}


class ActivityRead(BaseModel):
    id: str
    kind: str
    label: str
    state: Literal["queued", "running", "waiting", "success", "warning", "failed"]
    stage: str
    current: int = 0
    total: int | None = None
    percent: float | None = None
    started_at: datetime
    updated_at: datetime
    elapsed_seconds: int
    target_url: str
    message: str | None = None
    next_attempt_at: datetime | None = None
    counters: dict[str, int] = Field(default_factory=dict)


async def list_activity(session: AsyncSession) -> list[ActivityRead]:
    result: list[ActivityRead] = []
    for model, kind in (
        (ReferenceSyncJob, "reference"),
        (MediaPreparationJob, "media"),
        (PhotoOperationJob, "photo"),
    ):
        rows = (
            await session.execute(
                select(model, Community.name, Community.domain)
                .join(Community, model.community_id == Community.id)
                .where(
                    model.state.not_in(("ready", "failed", "transient"))
                    | model.id.in_(select(model.id).order_by(model.updated_at.desc()).limit(100))
                )
                .order_by(model.updated_at.desc())
            )
        ).all()
        for row, name, domain in rows:
            partial_media = (
                isinstance(row, MediaPreparationJob)
                and row.state == "transient"
                and row.error_code == "media_context_incomplete"
                and bool(row.result)
            )
            actual = row.kind if isinstance(row, PhotoOperationJob) else kind
            stage = row.stage if isinstance(row, PhotoOperationJob) else row.state
            counters: dict[str, int] = (
                row.progress
                if isinstance(row, ReferenceSyncJob)
                else row.counters
                if isinstance(row, PhotoOperationJob)
                else {}
            )
            prefix = (
                "downloads"
                if stage == "downloading"
                else "embeddings"
                if stage == "embedding"
                else None
            )
            current = (
                row.current
                if isinstance(row, PhotoOperationJob)
                else counters.get(f"{prefix}_done", 0)
                if prefix
                else counters.get("posts_scanned", 0)
            )
            total = (
                row.total
                if isinstance(row, PhotoOperationJob)
                else counters.get(f"{prefix}_total")
                if prefix
                else None
            )
            if partial_media:
                reference_count = (row.result or {}).get("reference_count")
                reference_target = (row.result or {}).get("reference_target")
                current = reference_count if isinstance(reference_count, int) else 0
                total = reference_target if isinstance(reference_target, int) else 0
            state: Literal["queued", "running", "waiting", "success", "warning", "failed"] = (
                "warning"
                if partial_media
                else "failed"
                if row.state == "failed" or row.error_code
                else "queued"
                if row.state == "queued"
                else "warning"
                if row.state == "transient"
                else "running"
                if row.state != "ready"
                else "warning"
                if row.result and row.result.get("warnings")
                else "success"
            )
            start = getattr(row, "started_at", None) or row.created_at
            finish = getattr(row, "finished_at", None)
            result.append(
                ActivityRead(
                    id=f"{actual}:{row.id}",
                    kind=actual,
                    label=f"{LABELS[actual]} · {name or domain}",
                    state=state,
                    stage="Недостаточно референсов"
                    if partial_media
                    else STAGES.get(stage, "Выполняется"),
                    current=current,
                    total=total,
                    percent=min(100, max(0, current * 100 / total)) if total else None,
                    counters=counters,
                    started_at=start,
                    updated_at=row.updated_at,
                    elapsed_seconds=max(0, int(((finish or utcnow()) - start).total_seconds())),
                    target_url=f"/communities/{row.community_id}",
                    message=(
                        f"Собрано {current} из {total} референсных фото. Найденные фото сохранены. "
                        "Для готовности нужно больше подходящих свежих фото сообщества. "
                        "Автоматический повтор не запланирован."
                    )
                    if partial_media
                    else "Операция не завершена. Проверьте доступ и повторите вручную."
                    if state == "failed"
                    else "Pinterest недоступен — использован резервный источник"
                    if row.result and "pinterest_fallback_used" in row.result.get("warnings", [])
                    else "Завершено с предупреждениями. Откройте результат."
                    if state == "warning"
                    else None,
                )
            )
    jobs = (
        await session.execute(
            select(CampaignPreparationJob, Campaign.name)
            .join(Campaign)
            .order_by(CampaignPreparationJob.updated_at.desc())
            .limit(100)
        )
    ).all()
    for job, name in jobs:
        result.append(
            ActivityRead(
                id=f"campaign-preparation:{job.id}",
                kind="campaign_preparation",
                label=f"Подготовка кампании · {name}",
                state="success"
                if job.state == "ready"
                else "failed"
                if job.state == "failed"
                else "warning"
                if job.state == "cancelled"
                else "queued"
                if job.state == "queued"
                else "running",
                stage="Группы и референсы"
                if job.stage == "communities"
                else "Фото и назначения"
                if job.stage == "photos"
                else "Готово",
                counters={
                    "Группы подготовлены": int(
                        (job.result or {}).get("communities_prepared", job.completed)
                    ),
                    "Стиль изучен": int((job.result or {}).get("styles_ready", 0)),
                    "Фото назначено": int((job.result or {}).get("newly_assigned", 0))
                    + int((job.result or {}).get("previously_assigned", 0)),
                },
                current=job.completed,
                total=job.total,
                started_at=job.created_at,
                updated_at=job.updated_at,
                elapsed_seconds=max(0, int((job.updated_at - job.created_at).total_seconds())),
                target_url=f"/campaigns/{job.campaign_id}",
            )
        )
    for run in (
        await session.scalars(
            select(CommunityDiscoveryRun)
            .order_by(CommunityDiscoveryRun.updated_at.desc())
            .limit(50)
        )
    ).all():
        result.append(
            ActivityRead(
                id=f"discovery:{run.id}",
                kind="discovery",
                label="Community Discovery",
                state="success"
                if run.state == "ready"
                else "failed"
                if run.state == "failed"
                else "queued"
                if run.state == "queued"
                else "running",
                stage={
                    "searching": "Searching communities",
                    "checking_activity": "Checking activity",
                    "analyzing_photos": "Analyzing photos",
                    "ranking_candidates": "Ranking candidates",
                }.get(run.stage, run.stage),
                current=int(run.counters.get("analyzed", run.query_cursor)),
                total=len(run.queries) if run.stage == "searching" else None,
                started_at=run.started_at or run.created_at,
                updated_at=run.updated_at,
                elapsed_seconds=max(
                    0,
                    int(
                        (
                            (run.finished_at or utcnow()) - (run.started_at or run.created_at)
                        ).total_seconds()
                    ),
                ),
                target_url=f"/discovery?grid={run.grid_id}&run={run.id}",
                counters={k: v for k, v in run.counters.items() if isinstance(v, int)},
                message=run.error_code,
            )
        )
    campaigns = (
        await session.scalars(
            select(Campaign)
            .where(
                Campaign.status.in_(("ready", "running", "monitoring")),
                Campaign.deleted_at.is_(None),
            )
            .order_by(Campaign.created_at.desc(), Campaign.id)
            .limit(100)
        )
    ).all()
    for campaign in campaigns:
        allocated = (
            await session.execute(
                select(Submission, Account.name)
                .outerjoin(Account)
                .where(Submission.campaign_id == campaign.id)
            )
        ).all()
        campaign_counters: dict[str, int] = {}
        receipts = confirmed = 0
        for submission, account_name in allocated:
            key = submission.status.value
            campaign_counters[key] = campaign_counters.get(key, 0) + 1
            receipts += submission.vk_send_receipt_post_id is not None
            if submission.submitted_at or key in ("submitted", "published"):
                confirmed += 1
                key = f"{account_name or 'Account'} · отправлено"
                campaign_counters[key] = campaign_counters.get(key, 0) + 1
        if receipts:
            campaign_counters["ID от VK"] = receipts
        monitoring = campaign.status.value == "monitoring"
        needs_review = sum(
            row.status.value == "sending" and row.error_code in SEND_REVIEW_CODES
            for row, _ in allocated
        )
        if needs_review:
            campaign_counters["Нужна проверка"] = needs_review
            campaign_counters["sending"] = max(
                0, campaign_counters.get("sending", 0) - needs_review
            )
        review_only = bool(needs_review) and not any(
            row.status.value == "pending"
            or (row.status.value == "sending" and row.error_code not in SEND_REVIEW_CODES)
            for row, _ in allocated
        )
        checking = any(
            row.vk_monitor_lease_until and row.vk_monitor_lease_until > utcnow()
            for row, _ in allocated
        )
        awaiting_publication = any(row.status.value == "submitted" for row, _ in allocated)
        monitoring_state: Literal["running", "waiting", "success", "warning"] = (
            "running"
            if checking
            else "waiting"
            if awaiting_publication
            else "success"
            if allocated and all(row.status.value == "published" for row, _ in allocated)
            else "warning"
        )
        result.append(
            ActivityRead(
                id=f"campaign:{campaign.id}",
                kind="campaign",
                label=campaign.name,
                state=monitoring_state
                if monitoring
                else "warning"
                if review_only
                else "running"
                if campaign.status.value == "running"
                else "success",
                stage=(
                    "Проверяем публикацию"
                    if checking
                    else "Ожидаем модерацию"
                    if awaiting_publication
                    else "Мониторинг завершён"
                )
                if monitoring
                else "Нужна проверка отправленных постов"
                if review_only
                else "Отправка"
                if campaign.status.value == "running"
                else "Проверка фото"
                if campaign.preparation_state == "awaiting_review"
                else "Готово к отправке",
                message=(
                    "Публикация ещё не подтверждена. Проверки выполняются периодически; "
                    "повторная отправка не требуется."
                )
                if monitoring and monitoring_state == "waiting"
                else (
                    f"Нужна проверка {needs_review} отправок. "
                    "Автоматическая проверка завершена; повторной отправки не будет."
                )
                if needs_review
                else None,
                counters=campaign_counters,
                current=confirmed,
                total=len(allocated),
                percent=100 * confirmed / len(allocated) if allocated else None,
                started_at=campaign.created_at,
                updated_at=max(
                    (row.updated_at for row, _ in allocated), default=campaign.created_at
                ),
                elapsed_seconds=0,
                target_url=f"/campaign-progress?campaign={campaign.id}",
            )
        )
    submission_rows = (
        await session.execute(
            select(Submission, Campaign.name, Community.name, Community.domain)
            .select_from(Submission)
            .join(Campaign, Submission.campaign_id == Campaign.id)
            .join(Community, Submission.community_id == Community.id)
            .where(
                Submission.vk_send_started_at.is_not(None)
                | Submission.vk_last_checked_at.is_not(None)
            )
            .where(
                (Submission.status.in_(("pending", "sending")))
                | (Submission.vk_monitor_lease_until > utcnow())
                | Submission.id.in_(
                    select(Submission.id).order_by(Submission.updated_at.desc()).limit(100)
                )
            )
            .order_by(Submission.updated_at.desc())
        )
    ).all()
    for row, name, community_name, domain in submission_rows:
        for kind, start, running, finish in (
            ("sending", row.vk_send_started_at, row.status.value == "sending", row.submitted_at),
            (
                "monitoring",
                row.vk_last_checked_at,
                bool(row.vk_monitor_lease_until and row.vk_monitor_lease_until > utcnow()),
                row.vk_last_checked_at,
            ),
        ):
            if start is None:
                continue
            manual_review = (
                kind == "sending"
                and row.status.value == "sending"
                and (row.error_code in SEND_REVIEW_CODES)
            )
            if manual_review:
                running = False
            upload_wait = (
                kind == "sending"
                and row.status.value == "pending"
                and row.error_code == "photo_upload_retry"
                and row.vk_send_next_at is not None
                and row.vk_send_next_at > utcnow()
            )
            state = (
                "warning"
                if manual_review
                else "running"
                if running
                else "waiting"
                if upload_wait
                else "queued"
                if kind == "sending" and row.status.value == "pending"
                else "failed"
                if row.status.value == "failed"
                else "success"
            )
            result.append(
                ActivityRead(
                    id=f"{kind}:{row.id}",
                    kind=kind,
                    label=(
                        f"{'Отправка поста' if kind == 'sending' else LABELS[kind]}"
                        f" · {name} · {community_name or domain}"
                    ),
                    state=state,
                    stage="Нужна проверка отправленного поста"
                    if manual_review
                    else "Ожидаем повторной загрузки фото"
                    if upload_wait
                    else STAGES.get(row.status.value, "Завершено"),
                    message=safe_result(row.error_code, row.error_message)[1]
                    if kind == "sending"
                    and (row.status.value == "failed" or upload_wait or manual_review)
                    else None,
                    next_attempt_at=row.vk_send_next_at if upload_wait else None,
                    started_at=start,
                    updated_at=row.updated_at,
                    elapsed_seconds=max(
                        0,
                        int(
                            (
                                (utcnow() if running else finish or row.updated_at) - start
                            ).total_seconds()
                        ),
                    ),
                    target_url=f"/campaigns/{row.campaign_id}",
                )
            )
    ordered = sorted(
        result,
        key=lambda item: (
            item.state not in ("running", "queued"),
            -item.updated_at.timestamp(),
            item.id,
        ),
    )
    return (
        [item for item in ordered if item.kind == "campaign"]
        + [
            item
            for item in ordered
            if item.kind != "campaign" and item.state in ("running", "queued")
        ]
        + [
            item
            for item in ordered
            if item.kind != "campaign" and item.state not in ("running", "queued")
        ][:100]
    )


@router.get("/activity", response_model=list[ActivityRead])
async def get_activity(session: Session) -> list[ActivityRead]:
    return await list_activity(session)
