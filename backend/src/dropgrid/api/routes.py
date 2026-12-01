from collections.abc import Sequence
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select

from dropgrid.api.access import owner_token_access, remote_user
from dropgrid.api.dependencies import VK, Limit, Offset, Session, Tokens, database
from dropgrid.api.schemas import (
    AccountCreate,
    AccountPatch,
    AccountRead,
    AccountTokenInput,
    AccountTokenRead,
    AccountValidationRead,
    CampaignCreate,
    CampaignPatch,
    CampaignPersonaRead,
    CampaignPreflight,
    CampaignRead,
    CampaignStart,
    CampaignStats,
    CampaignSummary,
    CapabilityInput,
    CapabilityRead,
    CommunityRead,
    CommunityResolveInput,
    DashboardRead,
    GridCategoryGendersInput,
    GridCategoryGendersRead,
    GridCommunityPage,
    GridCommunityPatch,
    GridCommunityRead,
    GridCreate,
    GridDetail,
    GridImport,
    GridImportRead,
    GridRead,
    GridSummary,
    GridText,
    PersonaPhotoKind,
    PersonaPhotoPatch,
    PersonaPhotoRead,
    PrepareRead,
    PublicationCheckRead,
    PublishedResult,
    SubmissionPage,
    TrackInput,
    TrackRead,
)
from dropgrid.db.models import Account, Campaign, Community, Grid, Submission
from dropgrid.db.session import Database
from dropgrid.domain.enums import SubmissionStatus
from dropgrid.domain.grid_parser import ParseGridResult, parse_grid
from dropgrid.integrations.vk.errors import VKInputError
from dropgrid.integrations.vk.helpers import parse_vk_audio_reference
from dropgrid.photos.images import LocalMediaStorage
from dropgrid.services import (
    account_tokens,
    campaigns,
    catalog,
    category_genders,
    persona_photos,
    sending,
    vk_accounts,
    workflow,
)
from dropgrid.services.catalog import InvalidGridError
from dropgrid.services.publication import PublicationMonitor

router = APIRouter(prefix="/api/v1")


@router.post("/submissions/{submission_id}/check-publication", response_model=PublicationCheckRead)
async def check_publication(
    submission_id: UUID, db: Annotated[Database, Depends(database)], client: VK, tokens: Tokens
) -> dict[str, object]:
    # Deliberately no Session dependency: no request transaction across VK reads.
    return await PublicationMonitor(db.sessions, client, tokens).check_submission(submission_id)


@router.get("/campaigns/{campaign_id}/published", response_model=list[PublishedResult])
async def campaign_published(
    campaign_id: UUID, session: Session, limit: Limit = 100, offset: Offset = 0
) -> list[PublishedResult]:
    return await workflow.published_results(session, campaign_id, limit, offset)


@router.get("/accounts", response_model=list[AccountRead])
async def accounts(session: Session, limit: Limit = 100, offset: Offset = 0) -> Sequence[Account]:
    return await catalog.list_entities(session, Account, limit, offset)


@router.post("/accounts/connect", response_model=AccountRead)
async def connect_account(
    data: AccountTokenInput, request: Request, session: Session, client: VK
) -> Account:
    owner_token_access(request, client.settings)
    return await account_tokens.connect_token(
        session, data.access_token, client, request.app.state.token_cipher, remote_user(request)
    )


@router.post("/accounts", response_model=AccountRead, status_code=201)
async def account_create(data: AccountCreate, request: Request, session: Session) -> Account:
    account = await catalog.create_account(session, data)
    account.owner = remote_user(request)
    await session.flush()
    return account


@router.get("/accounts/{entity_id}", response_model=AccountRead)
async def account_get(entity_id: UUID, session: Session) -> Account:
    return await catalog.get_entity(session, Account, entity_id)


@router.patch("/accounts/{entity_id}", response_model=AccountRead)
async def account_patch(entity_id: UUID, data: AccountPatch, session: Session) -> Account:
    return await catalog.patch_account(session, entity_id, data)


@router.put("/accounts/{account_id}/token", response_model=AccountTokenRead)
async def account_token_import(
    account_id: UUID, data: AccountTokenInput, request: Request, session: Session, client: VK
) -> AccountTokenRead:
    owner_token_access(request, client.settings)
    account = await account_tokens.import_token(
        session,
        account_id,
        data.access_token,
        client,
        request.app.state.token_cipher,
        remote_user(request),
    )
    assert account.vk_user_id is not None
    return AccountTokenRead(account_id=account.id, vk_user_id=account.vk_user_id, name=account.name)


@router.delete("/accounts/{account_id}/token", response_model=AccountRead)
async def account_token_clear(
    account_id: UUID, request: Request, session: Session, client: VK
) -> Account:
    owner_token_access(request, client.settings)
    account = await catalog.get_entity(session, Account, account_id)
    account.encrypted_access_token = None
    await session.flush()
    return account


@router.post("/accounts/{account_id}/vk/capabilities", response_model=CapabilityRead)
async def account_capabilities(
    account_id: UUID, data: CapabilityInput, session: Session, client: VK, tokens: Tokens
) -> dict[str, object]:
    return await account_tokens.capabilities(session, account_id, data.community_id, client, tokens)


@router.get("/accounts/{account_id}/persona-photos", response_model=list[PersonaPhotoRead])
async def account_persona_photos(account_id: UUID, session: Session) -> list[PersonaPhotoRead]:
    return await persona_photos.list_photos(session, account_id)


@router.post(
    "/accounts/{account_id}/persona-photos", response_model=PersonaPhotoRead, status_code=201
)
async def account_persona_photo_upload(
    account_id: UUID,
    kind: PersonaPhotoKind,
    request: Request,
    session: Session,
    tags: Annotated[list[str] | None, Query(max_length=20)] = None,
) -> PersonaPhotoRead:
    """Raw image body (JPEG/PNG/WEBP): one more selfie or other photo of the girl."""
    labels = [t.strip().casefold() for t in tags or [] if t.strip()]
    if any(len(t) > 40 for t in labels):
        raise InvalidGridError("Photo tag must contain at most 40 characters")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > persona_photos.MAX_UPLOAD_BYTES:
            raise InvalidGridError("Photo is too large")
        chunks.append(chunk)
    return await persona_photos.add_photo(
        session, account_id, kind, b"".join(chunks), request.app.state.photo_engine.storage, labels
    )


@router.patch("/accounts/{account_id}/persona-photos/{asset_id}", response_model=PersonaPhotoRead)
async def account_persona_photo_patch(
    account_id: UUID, asset_id: UUID, data: PersonaPhotoPatch, session: Session
) -> PersonaPhotoRead:
    return await persona_photos.patch_photo(session, account_id, asset_id, data)


@router.delete("/accounts/{account_id}/persona-photos/{asset_id}", status_code=204)
async def account_persona_photo_delete(account_id: UUID, asset_id: UUID, session: Session) -> None:
    await persona_photos.remove_photo(session, account_id, asset_id)


@router.get("/campaigns/{campaign_id}/persona", response_model=CampaignPersonaRead)
async def campaign_persona(
    campaign_id: UUID, session: Session, request: Request
) -> CampaignPersonaRead:
    return await persona_photos.campaign_persona(
        session, campaign_id, request.app.state.vk_client.settings
    )


@router.get("/communities", response_model=list[CommunityRead])
async def communities(
    session: Session, limit: Limit = 100, offset: Offset = 0
) -> Sequence[Community]:
    return await catalog.list_entities(session, Community, limit, offset)


@router.get("/communities/{entity_id}", response_model=CommunityRead)
async def community_get(entity_id: UUID, session: Session) -> Community:
    return await catalog.get_entity(session, Community, entity_id)


@router.get("/grids", response_model=list[GridSummary])
async def grids(session: Session, limit: Limit = 100, offset: Offset = 0) -> list[GridSummary]:
    return await workflow.grid_list(session, limit, offset)


@router.post("/grids", response_model=GridRead, status_code=201)
async def grid_create(data: GridCreate, session: Session) -> Grid:
    return await catalog.create_grid(session, data.name)


@router.post("/grids/parse", response_model=ParseGridResult)
async def grid_parse(data: GridText) -> ParseGridResult:
    return parse_grid(data.text)


@router.post("/grids/import", response_model=GridImportRead, status_code=201)
async def grid_import(data: GridImport, session: Session) -> GridImportRead:
    grid, parsed = await catalog.import_grid(session, data)
    return GridImportRead(grid=GridRead.model_validate(grid), preview=parsed)


@router.get("/grids/{entity_id}", response_model=GridDetail)
async def grid_get(
    entity_id: UUID, session: Session, limit: Limit = 100, offset: Offset = 0
) -> GridDetail:
    return await workflow.grid_detail(session, entity_id, limit, offset)


@router.delete("/grids/{entity_id}", status_code=204)
async def grid_delete(entity_id: UUID, session: Session) -> None:
    await catalog.delete_grid(session, entity_id)


@router.get("/grids/{grid_id}/category-genders", response_model=GridCategoryGendersRead)
async def grid_category_genders(grid_id: UUID, session: Session) -> GridCategoryGendersRead:
    return await category_genders.read(session, grid_id)


@router.put("/grids/{grid_id}/category-genders", response_model=GridCategoryGendersRead)
async def grid_category_genders_save(
    grid_id: UUID, data: GridCategoryGendersInput, session: Session
) -> GridCategoryGendersRead:
    return await category_genders.save(session, grid_id, data.items)


@router.get("/campaigns", response_model=list[CampaignSummary])
async def campaign_list(
    session: Session, limit: Limit = 100, offset: Offset = 0
) -> list[CampaignSummary]:
    return await workflow.campaign_list(session, limit, offset)


@router.post("/campaigns", response_model=CampaignRead, status_code=201)
async def campaign_create(data: CampaignCreate, session: Session) -> Campaign:
    return await campaigns.create_campaign(session, data)


@router.get("/campaigns/{entity_id}", response_model=CampaignSummary)
async def campaign_get(entity_id: UUID, session: Session) -> CampaignSummary:
    await catalog.get_entity(session, Campaign, entity_id)
    return (await workflow.campaign_list(session, 1, 0, entity_id))[0]


@router.patch("/campaigns/{entity_id}", response_model=CampaignRead)
async def campaign_patch(entity_id: UUID, data: CampaignPatch, session: Session) -> Campaign:
    return await campaigns.patch_campaign(session, entity_id, data)


@router.post("/campaigns/{entity_id}/prepare", response_model=PrepareRead)
async def campaign_prepare(entity_id: UUID, session: Session) -> PrepareRead:
    return await campaigns.prepare_campaign(session, entity_id)


@router.post("/accounts/{entity_id}/validate", response_model=AccountValidationRead)
async def account_validate(
    entity_id: UUID, session: Session, client: VK, tokens: Tokens
) -> AccountValidationRead:
    account, error = await vk_accounts.validate_account(session, entity_id, client, tokens)
    return AccountValidationRead(
        account=AccountRead.model_validate(account),
        valid=error is None,
        error=error.as_dict() if error else None,
    )


@router.post("/communities/{entity_id}/resolve", response_model=CommunityRead)
async def community_resolve(
    entity_id: UUID, data: CommunityResolveInput, session: Session, client: VK, tokens: Tokens
) -> Community:
    return await vk_accounts.resolve_community(session, entity_id, data.account_id, client, tokens)


Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=200)]


@router.get("/dashboard", response_model=DashboardRead)
async def dashboard_get(session: Session) -> DashboardRead:
    return await workflow.dashboard(session)


@router.get("/grids/{entity_id}/communities", response_model=GridCommunityPage)
async def grid_members(
    entity_id: UUID, session: Session, page: Page = 1, page_size: PageSize = 25
) -> GridCommunityPage:
    return await workflow.grid_members(session, entity_id, page, page_size)


@router.get("/campaigns/{entity_id}/stats", response_model=CampaignStats)
async def campaign_stats(entity_id: UUID, session: Session) -> CampaignStats:
    return await workflow.campaign_stats(session, entity_id)


@router.get("/campaigns/{entity_id}/submissions", response_model=SubmissionPage)
async def submission_list(
    entity_id: UUID,
    session: Session,
    page: Page = 1,
    page_size: PageSize = 25,
    status: SubmissionStatus | None = None,
    category: Annotated[str | None, Query(max_length=200)] = None,
) -> SubmissionPage:
    return await workflow.submission_list(session, entity_id, page, page_size, status, category)


@router.post("/tracks/parse", response_model=TrackRead)
async def track_parse(data: TrackInput) -> TrackRead:
    try:
        audio = parse_vk_audio_reference(data.track_url)
    except VKInputError:
        raise InvalidGridError(
            "Expected a VK audio link, for example https://vk.ru/audio1_2"
        ) from None
    return TrackRead(owner_id=audio.owner_id, audio_id=audio.media_id)


@router.patch("/grids/{grid_id}/communities/{community_id}", response_model=GridCommunityRead)
async def patch_grid_community(
    grid_id: UUID, community_id: UUID, data: GridCommunityPatch, session: Session
) -> GridCommunityRead:
    return await catalog.patch_grid_community(session, grid_id, community_id, data)


@router.post("/campaigns/{entity_id}/preflight", response_model=CampaignPreflight)
async def campaign_preflight(
    entity_id: UUID, data: CampaignStart, request: Request, session: Session
) -> dict[str, object]:
    settings = request.app.state.vk_client.settings
    report, _ = await sending.preflight(
        session,
        entity_id,
        data.account_id,
        data.max_submissions,
        LocalMediaStorage(settings.media_storage_dir),
        settings,
        account_ids=data.account_ids,
    )
    return report


@router.post("/campaigns/{entity_id}/start", response_model=CampaignRead)
async def campaign_start(
    entity_id: UUID, data: CampaignStart, request: Request, session: Session
) -> Campaign:
    settings = request.app.state.vk_client.settings
    return await sending.start_campaign(
        session,
        entity_id,
        data.account_id,
        data.max_submissions,
        LocalMediaStorage(settings.media_storage_dir),
        settings,
        account_ids=data.account_ids,
    )


@router.post("/campaigns/{entity_id}/cancel", response_model=CampaignRead)
async def campaign_cancel(entity_id: UUID, session: Session) -> Campaign:
    return await sending.cancel_campaign(session, entity_id)


@router.delete("/campaigns/{entity_id}", status_code=204)
async def campaign_delete(entity_id: UUID, session: Session) -> None:
    await campaigns.delete_campaign(session, entity_id)


@router.get("/account-usage")
async def account_usage(session: Session, request: Request) -> dict[str, object]:
    from dropgrid.db.models import Account, CampaignAccount

    rows = (
        await session.execute(
            select(CampaignAccount, Campaign.name, Account.name, Account.campaign_send_quota)
            .join(Campaign, Campaign.id == CampaignAccount.campaign_id)
            .join(Account, Account.id == CampaignAccount.account_id)
            .where(
                CampaignAccount.enabled.is_(True),
                Campaign.status.in_(("ready", "running", "monitoring")),
                Campaign.deleted_at.is_(None),
            )
            .order_by(Campaign.created_at.desc())
        )
    ).all()
    items = []
    for membership, campaign_name, _account_name, _quota in rows:
        assigned = (
            await session.scalar(
                select(func.count())
                .select_from(Submission)
                .where(
                    Submission.campaign_id == membership.campaign_id,
                    Submission.account_id == membership.account_id,
                )
            )
            or 0
        )
        sent = (
            await session.scalar(
                select(func.count())
                .select_from(Submission)
                .where(
                    Submission.campaign_id == membership.campaign_id,
                    Submission.account_id == membership.account_id,
                    Submission.submitted_at.is_not(None),
                )
            )
            or 0
        )
        items.append(
            {
                "account_id": membership.account_id,
                "campaign_id": membership.campaign_id,
                "campaign": campaign_name,
                "assigned": assigned,
                "sent": sent,
                "quota": membership.max_submissions,
            }
        )
    return {
        "default_quota": request.app.state.vk_client.settings.account_campaign_send_quota,
        "items": items,
    }
