from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Query, Request
from fastapi.responses import Response

from dropgrid.api.dependencies import database, token_provider, vk_client
from dropgrid.reports.schemas import ReportOptions, ReportRead, ReportSummary
from dropgrid.reports.service import CampaignReports, export_csv

router = APIRouter(prefix="/api/v1/campaigns/{campaign_id}/reports", tags=["reports"])


def reports_service(request: Request) -> CampaignReports:
    return CampaignReports(database(request).sessions, vk_client(request), token_provider(request))


Reports = Annotated[CampaignReports, Depends(reports_service)]


@router.post("", response_model=ReportRead, status_code=202)
async def create_report(
    campaign_id: UUID,
    background: BackgroundTasks,
    service: Reports,
    options: Annotated[ReportOptions | None, Body()] = None,
) -> ReportRead:
    report, created = await service.create(campaign_id, options)
    if created:
        background.add_task(service.generate, report.id)
    return report


@router.get("", response_model=list[ReportSummary])
async def list_reports(campaign_id: UUID, service: Reports) -> list[ReportSummary]:
    return await service.list_reports(campaign_id)


@router.get("/{report_id}", response_model=ReportRead)
async def get_report(campaign_id: UUID, report_id: UUID, service: Reports) -> ReportRead:
    return await service.get(campaign_id, report_id)


@router.get("/{report_id}/export.csv")
async def download_report(
    campaign_id: UUID,
    report_id: UUID,
    service: Reports,
    bucket: Annotated[Literal["gte300", "lt300", "unavailable", "all"], Query()] = "all",
) -> Response:
    report = await service.get(campaign_id, report_id)
    return Response(
        content=export_csv(report, bucket),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="dropgrid-{report_id}-{bucket}.csv"',
            "Cache-Control": "no-store",
        },
    )
