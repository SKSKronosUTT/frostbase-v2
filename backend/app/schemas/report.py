"""Contratos del módulo de reportes (solo lectura).

Todos los reportes son agregados sobre datos ya existentes. Los rangos se
expresan como fechas locales inclusivas y el servicio los resuelve a un
intervalo UTC semiabierto ``[start, end_exclusive)`` para no depender de la
zona horaria del navegador.
"""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

ReportKey = Literal["cold-chain", "alerts", "trips", "ingestion", "readings"]
PreviewReportKey = Literal["cold-chain", "alerts", "trips", "ingestion"]
ExportFormat = Literal["csv", "xlsx"]
AlertType = Literal["temperatura", "humedad", "desconexion", "puerta"]

ColdChainGroupBy = Literal["day", "truck", "day_truck"]
AlertsGroupBy = Literal["day", "type", "truck"]
TripsGroupBy = Literal["day", "driver", "truck"]
IngestionGroupBy = Literal["day", "truck", "day_truck"]


# --------------------------------------------------------------------------
# Envelope común
# --------------------------------------------------------------------------


class ReportWarning(BaseModel):
    """Aviso no bloqueante (retención, completitud no calculable, etc.)."""

    code: str
    message: str


class ReportResolvedRange(BaseModel):
    """Intervalo UTC real usado en las consultas."""

    start: datetime
    end_exclusive: datetime


class ReportRangeEcho(BaseModel):
    """Eco de los filtros recibidos para que el cliente pueda mostrarlos."""

    date_from: date
    date_to: date
    truck_id: int | None = None
    group_by: str


class ReportMeta(BaseModel):
    report: PreviewReportKey
    generated_at: datetime
    timezone: str
    range: ReportRangeEcho
    resolved: ReportResolvedRange
    row_limit: int
    truncated: bool
    warnings: list[ReportWarning] = Field(default_factory=list)


class ReportThresholds(BaseModel):
    """Umbrales globales de referencia; los overrides por camión son internos."""

    temperature_min: float
    temperature_max: float
    humidity_min: float
    humidity_max: float


# --------------------------------------------------------------------------
# Catálogo
# --------------------------------------------------------------------------


class ReportRetentionOut(BaseModel):
    readings_days: int
    resolved_alerts_days: int


class ReportKindOut(BaseModel):
    key: ReportKey
    label: str
    preview: bool
    export_formats: list[ExportFormat]
    default_group_by: str | None = None
    group_by_options: list[str] = Field(default_factory=list)
    max_range_days: int
    max_export_rows: int


class ReportCatalogOut(BaseModel):
    timezone: str
    retention: ReportRetentionOut
    max_preview_rows: int
    reports: list[ReportKindOut]
    generated_at: datetime


# --------------------------------------------------------------------------
# Cadena de frío
# --------------------------------------------------------------------------


class ColdChainRow(BaseModel):
    bucket: date | None = None
    truck_id: int | None = None
    truck_plate: str | None = None
    readings: int
    readings_in_range: int
    readings_out_of_range: int
    in_range_pct: float | None = None
    temperature_avg: float | None = None
    temperature_min: float | None = None
    temperature_max: float | None = None
    humidity_avg: float | None = None
    humidity_min: float | None = None
    humidity_max: float | None = None
    first_reading_at: datetime | None = None
    last_reading_at: datetime | None = None
    alerts_started: int = 0


class ColdChainSummary(BaseModel):
    trucks_with_data: int
    trucks_with_overrides: int
    readings: int
    readings_in_range: int
    readings_out_of_range: int
    in_range_pct: float | None = None
    temperature_avg: float | None = None
    temperature_min: float | None = None
    temperature_max: float | None = None
    humidity_avg: float | None = None
    humidity_min: float | None = None
    humidity_max: float | None = None
    alerts_started: int
    thresholds: ReportThresholds


class ColdChainReportOut(BaseModel):
    meta: ReportMeta
    summary: ColdChainSummary
    rows: list[ColdChainRow]


# --------------------------------------------------------------------------
# Alertas
# --------------------------------------------------------------------------


class AlertsRow(BaseModel):
    bucket: date | None = None
    alert_type: str | None = None
    truck_id: int | None = None
    truck_plate: str | None = None
    total: int
    active: int
    resolved: int
    acknowledged: int
    avg_resolution_seconds: float | None = None
    max_resolution_seconds: int | None = None


class AlertsSummary(BaseModel):
    total: int
    active: int
    resolved: int
    acknowledged: int
    by_type: dict[str, int] = Field(default_factory=dict)
    avg_resolution_seconds: float | None = None
    p95_resolution_seconds: float | None = None
    max_resolution_seconds: int | None = None
    door_alerts: int


class AlertsReportOut(BaseModel):
    meta: ReportMeta
    summary: AlertsSummary
    rows: list[AlertsRow]


# --------------------------------------------------------------------------
# Viajes y entregas
# --------------------------------------------------------------------------


class FailureReasonOut(BaseModel):
    reason: str
    count: int


class TripsRow(BaseModel):
    bucket: date | None = None
    driver_id: int | None = None
    driver_name: str | None = None
    truck_id: int | None = None
    truck_plate: str | None = None
    trips: int
    completed_trips: int
    in_progress_trips: int
    orders: int
    delivered_orders: int
    failed_orders: int
    pending_orders: int
    delivery_rate_pct: float | None = None
    avg_trip_duration_seconds: float | None = None
    avg_order_delivery_seconds: float | None = None
    top_failure_reason: str | None = None


class TripsSummary(BaseModel):
    trips: int
    completed_trips: int
    in_progress_trips: int
    orders: int
    delivered_orders: int
    failed_orders: int
    pending_orders: int
    delivery_rate_pct: float | None = None
    avg_trip_duration_seconds: float | None = None
    avg_order_delivery_seconds: float | None = None
    top_failure_reasons: list[FailureReasonOut] = Field(default_factory=list)


class TripsReportOut(BaseModel):
    meta: ReportMeta
    summary: TripsSummary
    rows: list[TripsRow]


# --------------------------------------------------------------------------
# Ingesta y conectividad
# --------------------------------------------------------------------------


class IngestionRow(BaseModel):
    bucket: date | None = None
    truck_id: int | None = None
    truck_plate: str | None = None
    readings: int
    first_reading_at: datetime | None = None
    last_reading_at: datetime | None = None
    gap_count: int
    max_gap_seconds: int | None = None
    gap_seconds_total: int
    door_events: int
    door_open_events: int
    completeness_pct: float | None = None


class IngestionSummary(BaseModel):
    trucks_with_data: int
    devices_reporting: int
    readings: int
    first_reading_at: datetime | None = None
    last_reading_at: datetime | None = None
    gap_count: int
    max_gap_seconds: int | None = None
    gap_seconds_total: int
    door_events: int
    door_open_events: int
    disconnection_alerts: int
    completeness_pct: float | None = None


class IngestionReportOut(BaseModel):
    meta: ReportMeta
    summary: IngestionSummary
    rows: list[IngestionRow]


# --------------------------------------------------------------------------
# Parámetros de consulta
# --------------------------------------------------------------------------


class ReportRangeQuery(BaseModel):
    """Filtros comunes a todos los reportes.

    ``date_from`` y ``date_to`` son fechas locales inclusivas. Si se omiten,
    el servicio usa los últimos 7 días (hoy incluido).
    """

    date_from: date | None = None
    date_to: date | None = None
    truck_id: int | None = Field(default=None, ge=1)


class ReportPreviewQuery(ReportRangeQuery):
    row_limit: int = Field(default=1000, ge=1, le=10000)


class ColdChainQuery(ReportPreviewQuery):
    group_by: ColdChainGroupBy = "day"
    include_empty: bool = False


class ColdChainExportQuery(ReportRangeQuery):
    group_by: ColdChainGroupBy = "day"
    include_empty: bool = False
    format: ExportFormat = "csv"
    excel: bool = False


class AlertsQuery(ReportPreviewQuery):
    group_by: AlertsGroupBy = "day"
    alert_type: AlertType | None = None


class AlertsExportQuery(ReportRangeQuery):
    group_by: AlertsGroupBy = "day"
    alert_type: AlertType | None = None
    format: ExportFormat = "csv"
    excel: bool = False


class TripsQuery(ReportPreviewQuery):
    group_by: TripsGroupBy = "day"
    driver_id: int | None = Field(default=None, ge=1)


class TripsExportQuery(ReportRangeQuery):
    group_by: TripsGroupBy = "day"
    driver_id: int | None = Field(default=None, ge=1)
    format: ExportFormat = "csv"
    excel: bool = False


class IngestionQuery(ReportPreviewQuery):
    group_by: IngestionGroupBy = "day"
    device_id: int | None = Field(default=None, ge=1)
    gap_threshold_seconds: int | None = Field(default=None, ge=10, le=86400)
    sampling_interval_seconds: int | None = Field(default=None, ge=1, le=3600)
    include_empty: bool = False


class IngestionExportQuery(ReportRangeQuery):
    group_by: IngestionGroupBy = "day"
    device_id: int | None = Field(default=None, ge=1)
    gap_threshold_seconds: int | None = Field(default=None, ge=10, le=86400)
    sampling_interval_seconds: int | None = Field(default=None, ge=1, le=3600)
    include_empty: bool = False
    format: ExportFormat = "csv"
    excel: bool = False


class ReadingsExportQuery(ReportRangeQuery):
    device_id: int | None = Field(default=None, ge=1)
    format: ExportFormat = "csv"
    excel: bool = False
