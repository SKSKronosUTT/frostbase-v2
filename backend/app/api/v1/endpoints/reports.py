"""Endpoints de reportes administrativos (solo lectura)."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from app.api.deps import CurrentAdmin, DbSession
from app.core.config import settings
from app.core.ratelimit import RateLimit
from app.models.admin import Admin
from app.schemas.report import (
    AlertsExportQuery,
    AlertsQuery,
    AlertsReportOut,
    ColdChainExportQuery,
    ColdChainQuery,
    ColdChainReportOut,
    IngestionExportQuery,
    IngestionQuery,
    IngestionReportOut,
    ReadingsExportQuery,
    ReportCatalogOut,
    TripsExportQuery,
    TripsQuery,
    TripsReportOut,
)
from app.services import report_service

router = APIRouter(prefix="/reports", tags=["Reportes"])

_preview_limiter = RateLimit(
    "reports-preview",
    limit=settings.report_preview_rate_limit,
    window_seconds=60,
)
_export_limiter = RateLimit(
    "reports-export",
    limit=settings.report_export_rate_limit,
    window_seconds=60,
)


def _check_rate_limit(
    limiter: RateLimit,
    request: Request,
    response: Response,
    admin: Admin,
) -> None:
    decision = limiter.hit(request, response, extra=str(admin.id))
    if decision.allowed:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            "Demasiadas solicitudes al generar reportes. "
            f"Intenta de nuevo en {decision.retry_after} s."
        ),
        headers={
            "Retry-After": str(decision.retry_after),
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(decision.reset_after),
        },
    )


@router.get("/catalog", response_model=ReportCatalogOut)
def report_catalog(
    request: Request,
    response: Response,
    admin: CurrentAdmin,
) -> ReportCatalogOut:
    _check_rate_limit(_preview_limiter, request, response, admin)
    return report_service.get_catalog()


# --------------------------------------------------------------------------
# Cadena de frío
# --------------------------------------------------------------------------


@router.get("/cold-chain", response_model=ColdChainReportOut)
def cold_chain_report(
    query: Annotated[ColdChainQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> ColdChainReportOut:
    _check_rate_limit(_preview_limiter, request, response, admin)
    return report_service.cold_chain(db, query)


@router.get("/cold-chain/export")
def cold_chain_export(
    query: Annotated[ColdChainExportQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> Response:
    _check_rate_limit(_export_limiter, request, response, admin)
    if query.format == "xlsx":
        return report_service.cold_chain_xlsx(db, query)
    return report_service.cold_chain_csv(db, query)


# --------------------------------------------------------------------------
# Alertas
# --------------------------------------------------------------------------


@router.get("/alerts", response_model=AlertsReportOut)
def alerts_report(
    query: Annotated[AlertsQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> AlertsReportOut:
    _check_rate_limit(_preview_limiter, request, response, admin)
    return report_service.alerts(db, query)


@router.get("/alerts/export")
def alerts_export(
    query: Annotated[AlertsExportQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> Response:
    _check_rate_limit(_export_limiter, request, response, admin)
    if query.format == "xlsx":
        return report_service.alerts_xlsx(db, query)
    return report_service.alerts_csv(db, query)


# --------------------------------------------------------------------------
# Viajes y entregas
# --------------------------------------------------------------------------


@router.get("/trips", response_model=TripsReportOut)
def trips_report(
    query: Annotated[TripsQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> TripsReportOut:
    _check_rate_limit(_preview_limiter, request, response, admin)
    return report_service.trips(db, query)


@router.get("/trips/export")
def trips_export(
    query: Annotated[TripsExportQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> Response:
    _check_rate_limit(_export_limiter, request, response, admin)
    if query.format == "xlsx":
        return report_service.trips_xlsx(db, query)
    return report_service.trips_csv(db, query)


# --------------------------------------------------------------------------
# Ingesta y conectividad
# --------------------------------------------------------------------------


@router.get("/ingestion", response_model=IngestionReportOut)
def ingestion_report(
    query: Annotated[IngestionQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> IngestionReportOut:
    _check_rate_limit(_preview_limiter, request, response, admin)
    return report_service.ingestion(db, query)


@router.get("/ingestion/export")
def ingestion_export(
    query: Annotated[IngestionExportQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> Response:
    _check_rate_limit(_export_limiter, request, response, admin)
    if query.format == "xlsx":
        return report_service.ingestion_xlsx(db, query)
    return report_service.ingestion_csv(db, query)


# --------------------------------------------------------------------------
# Lecturas crudas
# --------------------------------------------------------------------------


@router.get("/readings/export")
def readings_export(
    query: Annotated[ReadingsExportQuery, Query()],
    request: Request,
    response: Response,
    db: DbSession,
    admin: CurrentAdmin,
) -> Response:
    _check_rate_limit(_export_limiter, request, response, admin)
    if query.format == "xlsx":
        return report_service.readings_xlsx(db, query)
    return report_service.readings_csv(db, query)
