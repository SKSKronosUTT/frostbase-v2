"""Lógica de los reportes: rango local, rollup, resumen y CSV.

Las consultas del repositorio devuelven el grano más fino; aquí se agrupa al
``group_by`` solicitado y se redondean los valores de presentación. Los
porcentajes se recalculan siempre desde contadores, nunca promediando
porcentajes ya calculados.
"""

import csv
import hashlib
import io
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast

from fastapi import HTTPException, status
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from app.core.cache import cache_get, cache_set
from app.core.config import settings as app_settings
from app.core.database import SessionLocal
from app.repositories import reports as reports_repo
from app.schemas.report import (
    AlertsReportOut,
    AlertsRow,
    AlertsSummary,
    ColdChainReportOut,
    ColdChainRow,
    ColdChainSummary,
    FailureReasonOut,
    IngestionReportOut,
    IngestionRow,
    IngestionSummary,
    PreviewReportKey,
    ReportCatalogOut,
    ReportKey,
    ReportKindOut,
    ReportMeta,
    ReportRangeEcho,
    ReportResolvedRange,
    ReportRetentionOut,
    ReportThresholds,
    ReportWarning,
    TripsReportOut,
    TripsRow,
    TripsSummary,
)
from app.services import report_xlsx, settings_service
from app.utils.time import ensure_utc, utcnow

REPORT_LABELS = {
    "cold-chain": "Cadena de frío",
    "alerts": "Alertas",
    "trips": "Viajes y entregas",
    "ingestion": "Ingesta y conectividad",
    "readings": "Lecturas detalladas",
}

GROUP_BY_OPTIONS = {
    "cold-chain": ["day", "truck", "day_truck"],
    "alerts": ["day", "type", "truck"],
    "trips": ["day", "driver", "truck"],
    "ingestion": ["day", "truck", "day_truck"],
    "readings": [],
}

DEFAULT_GROUP_BY = {
    "cold-chain": "day",
    "alerts": "day",
    "trips": "day",
    "ingestion": "day",
    "readings": None,
}

TELEMETRY_REPORTS = {"cold-chain", "ingestion", "readings"}


@dataclass(frozen=True)
class ResolvedRange:
    date_from: date
    date_to: date
    start_utc: datetime
    end_utc: datetime


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------


def _max_range_days(report: str) -> int:
    if report == "alerts":
        return app_settings.report_alerts_max_range_days
    if report == "trips":
        return app_settings.report_trips_max_range_days
    return app_settings.report_telemetry_max_range_days


def resolve_range(query: Any, report: str) -> ResolvedRange:
    """Convierte fechas locales inclusivas a un intervalo UTC semiabierto."""
    today = datetime.now(app_settings.tz).date()
    date_to = query.date_to or today
    date_from = query.date_from or (date_to - timedelta(days=6))

    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="La fecha inicial no puede ser posterior a la final",
        )

    max_days = _max_range_days(report)
    if (date_to - date_from).days + 1 > max_days:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"El rango máximo para este reporte es de {max_days} días",
        )

    start_local = datetime.combine(date_from, time.min, tzinfo=app_settings.tz)
    end_local = datetime.combine(
        date_to + timedelta(days=1), time.min, tzinfo=app_settings.tz
    )
    return ResolvedRange(
        date_from=date_from,
        date_to=date_to,
        start_utc=start_local.astimezone(UTC),
        end_utc=end_local.astimezone(UTC),
    )


def _round(value: Any, digits: int = 1) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    return int(value)


def _window_warning(report: str, resolved: ResolvedRange) -> ReportWarning | None:
    """Avisa si el rango pedido supera lo que conserva la retención."""
    if report not in TELEMETRY_REPORTS:
        return None
    retention = app_settings.readings_retention_days
    oldest = datetime.now(app_settings.tz).date() - timedelta(days=retention)
    if resolved.date_from >= oldest:
        return None
    return ReportWarning(
        code="range_exceeds_retention",
        message=(
            f"Solo se conservan {retention} días de lecturas; "
            "las fechas anteriores pueden aparecer incompletas."
        ),
    )


def _meta(
    report: str,
    query: Any,
    resolved: ResolvedRange,
    *,
    row_limit: int,
    truncated: bool,
    warnings: list[ReportWarning],
) -> ReportMeta:
    return ReportMeta(
        report=cast(PreviewReportKey, report),
        generated_at=utcnow(),
        timezone=app_settings.app_timezone,
        range=ReportRangeEcho(
            date_from=resolved.date_from,
            date_to=resolved.date_to,
            truck_id=query.truck_id,
            group_by=getattr(query, "group_by", "") or "",
        ),
        resolved=ReportResolvedRange(
            start=resolved.start_utc,
            end_exclusive=resolved.end_utc,
        ),
        row_limit=row_limit,
        truncated=truncated,
        warnings=warnings,
    )


def _cache_key(report: str, query: Any, setting: Any) -> str:
    payload = json.dumps(query.model_dump(mode="json"), sort_keys=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
    updated = ensure_utc(setting.updated_at)
    return f"reports:{report}:{digest}:{updated.isoformat() if updated else ''}"


def _from_cache(model: Any, key: str) -> Any | None:
    cached = cache_get(key)
    if not cached:
        return None
    try:
        return model.model_validate_json(cached)
    except ValueError:
        return None


def _store_cache(key: str, report: Any) -> None:
    cache_set(key, report.model_dump_json(), app_settings.report_cache_seconds)


def _limit_rows(rows: list[Any], limit: int | None) -> tuple[list[Any], bool]:
    if limit is None or len(rows) <= limit:
        return rows, False
    return rows[:limit], True


def _sort_key(value: Any) -> tuple[bool, Any]:
    """Ordena ``None`` al final de forma estable."""
    return (value is None, value)


# --------------------------------------------------------------------------
# Catálogo
# --------------------------------------------------------------------------


def get_catalog() -> ReportCatalogOut:
    kinds = [
        ReportKindOut(
            key=cast(ReportKey, report),
            label=REPORT_LABELS[report],
            preview=report != "readings",
            export_formats=["csv", "xlsx"],
            default_group_by=DEFAULT_GROUP_BY[report],
            group_by_options=GROUP_BY_OPTIONS[report],
            max_range_days=_max_range_days(report),
            max_export_rows=app_settings.report_max_export_rows,
        )
        for report in REPORT_LABELS
    ]
    return ReportCatalogOut(
        timezone=app_settings.app_timezone,
        retention=ReportRetentionOut(
            readings_days=app_settings.readings_retention_days,
            resolved_alerts_days=app_settings.resolved_alerts_retention_days,
        ),
        max_preview_rows=app_settings.report_max_preview_rows,
        reports=kinds,
        generated_at=utcnow(),
    )


# --------------------------------------------------------------------------
# Cadena de frío
# --------------------------------------------------------------------------


def _cold_chain_payload(
    db: Session,
    query: Any,
    resolved: ResolvedRange,
    *,
    limit: int | None,
) -> tuple[ColdChainSummary, list[ColdChainRow], bool]:
    setting = settings_service.get_settings(db)
    rows = reports_repo.cold_chain_rows(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        global_temp_min=setting.temperature_min,
        global_temp_max=setting.temperature_max,
        global_hum_min=setting.humidity_min,
        global_hum_max=setting.humidity_max,
    )
    alert_rows = reports_repo.cold_chain_alerts(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
    )
    alerts_by_key = {
        (row["bucket"], row["truck_id"]): _as_int(row["alerts_started"])
        for row in alert_rows
    }

    group_by = query.group_by
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}

    for row in rows:
        key = _cold_chain_key(row, group_by)
        acc = buckets.setdefault(
            key,
            {
                "bucket": row["bucket"],
                "truck_id": row["truck_id"],
                "truck_plate": row["truck_plate"],
                "readings": 0,
                "in_range": 0,
                "out_range": 0,
                "temp_weighted": 0.0,
                "temp_min": None,
                "temp_max": None,
                "hum_weighted": 0.0,
                "hum_min": None,
                "hum_max": None,
                "first": None,
                "last": None,
                "has_override": False,
                "alerts_started": 0,
            },
        )
        readings = _as_int(row["readings"])
        acc["readings"] += readings
        acc["in_range"] += _as_int(row["readings_in_range"])
        acc["out_range"] += _as_int(row["readings_out_of_range"])
        temp_avg = _as_float(row["temperature_avg"])
        if temp_avg is not None:
            acc["temp_weighted"] += temp_avg * readings
        hum_avg = _as_float(row["humidity_avg"])
        if hum_avg is not None:
            acc["hum_weighted"] += hum_avg * readings
        for field, target, reducer in (
            ("temperature_min", "temp_min", min),
            ("temperature_max", "temp_max", max),
            ("humidity_min", "hum_min", min),
            ("humidity_max", "hum_max", max),
        ):
            value = _as_float(row[field])
            if value is None:
                continue
            current = acc[target]
            acc[target] = value if current is None else reducer(current, value)
        first = row["first_reading_at"]
        last = row["last_reading_at"]
        if first is not None and (acc["first"] is None or first < acc["first"]):
            acc["first"] = first
        if last is not None and (acc["last"] is None or last > acc["last"]):
            acc["last"] = last
        acc["has_override"] = acc["has_override"] or bool(row["has_override"])
        acc["alerts_started"] += alerts_by_key.get((row["bucket"], row["truck_id"]), 0)

    result: list[ColdChainRow] = []
    for key, acc in buckets.items():
        readings = acc["readings"]
        bucket, truck_id, plate = _cold_chain_identity(key, acc, group_by)
        result.append(
            ColdChainRow(
                bucket=bucket,
                truck_id=truck_id,
                truck_plate=plate,
                readings=readings,
                readings_in_range=acc["in_range"],
                readings_out_of_range=acc["out_range"],
                in_range_pct=(
                    _round(acc["in_range"] * 100.0 / readings) if readings else None
                ),
                temperature_avg=(
                    _round(acc["temp_weighted"] / readings) if readings else None
                ),
                temperature_min=_round(acc["temp_min"]),
                temperature_max=_round(acc["temp_max"]),
                humidity_avg=(
                    _round(acc["hum_weighted"] / readings) if readings else None
                ),
                humidity_min=_round(acc["hum_min"]),
                humidity_max=_round(acc["hum_max"]),
                first_reading_at=acc["first"],
                last_reading_at=acc["last"],
                alerts_started=acc["alerts_started"],
            )
        )

    if query.include_empty and group_by == "truck":
        present = {row.truck_id for row in result}
        for truck in reports_repo.active_trucks(db, truck_id=query.truck_id):
            if truck["id"] in present:
                continue
            result.append(
                ColdChainRow(
                    bucket=None,
                    truck_id=truck["id"],
                    truck_plate=truck["plate"],
                    readings=0,
                    readings_in_range=0,
                    readings_out_of_range=0,
                    in_range_pct=None,
                    alerts_started=0,
                )
            )

    result.sort(key=_cold_chain_order)
    limited, truncated = _limit_rows(result, limit)

    summary_row = reports_repo.cold_chain_summary(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        global_temp_min=setting.temperature_min,
        global_temp_max=setting.temperature_max,
        global_hum_min=setting.humidity_min,
        global_hum_max=setting.humidity_max,
    )
    summary = ColdChainSummary(
        trucks_with_data=_as_int(summary_row["trucks_with_data"]),
        trucks_with_overrides=_as_int(summary_row["trucks_with_overrides"]),
        readings=_as_int(summary_row["readings"]),
        readings_in_range=_as_int(summary_row["readings_in_range"]),
        readings_out_of_range=_as_int(summary_row["readings_out_of_range"]),
        in_range_pct=_round(summary_row["in_range_pct"]),
        temperature_avg=_round(summary_row["temperature_avg"]),
        temperature_min=_round(summary_row["temperature_min"]),
        temperature_max=_round(summary_row["temperature_max"]),
        humidity_avg=_round(summary_row["humidity_avg"]),
        humidity_min=_round(summary_row["humidity_min"]),
        humidity_max=_round(summary_row["humidity_max"]),
        alerts_started=sum(alerts_by_key.values()),
        thresholds=ReportThresholds(
            temperature_min=setting.temperature_min,
            temperature_max=setting.temperature_max,
            humidity_min=setting.humidity_min,
            humidity_max=setting.humidity_max,
        ),
    )
    return summary, limited, truncated


def _cold_chain_key(row: Any, group_by: str) -> tuple[Any, ...]:
    if group_by == "day":
        return (row["bucket"],)
    if group_by == "truck":
        return (row["truck_id"],)
    return (row["bucket"], row["truck_id"])


def _cold_chain_identity(
    key: tuple[Any, ...], acc: dict[str, Any], group_by: str
) -> tuple[date | None, int | None, str | None]:
    if group_by == "day":
        return key[0], None, None
    if group_by == "truck":
        return None, key[0], acc["truck_plate"]
    return key[0], key[1], acc["truck_plate"]


def _cold_chain_order(row: ColdChainRow) -> tuple[Any, ...]:
    return (
        _sort_key(row.bucket),
        _sort_key(row.truck_plate),
    )


def cold_chain(db: Session, query: Any) -> ColdChainReportOut:
    resolved = resolve_range(query, "cold-chain")
    setting = settings_service.get_settings(db)
    cache_key = _cache_key("cold-chain", query, setting)
    cached = _from_cache(ColdChainReportOut, cache_key)
    if cached is not None:
        return cached

    summary, rows, truncated = _cold_chain_payload(
        db, query, resolved, limit=query.row_limit
    )
    warnings = [
        warning
        for warning in (_window_warning("cold-chain", resolved),)
        if warning is not None
    ]
    report = ColdChainReportOut(
        meta=_meta(
            "cold-chain",
            query,
            resolved,
            row_limit=query.row_limit,
            truncated=truncated,
            warnings=warnings,
        ),
        summary=summary,
        rows=rows,
    )
    _store_cache(cache_key, report)
    return report


# --------------------------------------------------------------------------
# Alertas
# --------------------------------------------------------------------------


def _alerts_payload(
    db: Session,
    query: Any,
    resolved: ResolvedRange,
    *,
    limit: int | None,
) -> tuple[AlertsSummary, list[AlertsRow], bool]:
    rows = reports_repo.alerts_rows(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        alert_type=query.alert_type,
    )
    group_by = query.group_by
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}

    for row in rows:
        key = _alerts_key(row, group_by)
        acc = buckets.setdefault(
            key,
            {
                "bucket": row["bucket"],
                "alert_type": row["alert_type"],
                "truck_id": row["truck_id"],
                "truck_plate": row["truck_plate"],
                "total": 0,
                "active": 0,
                "resolved": 0,
                "acknowledged": 0,
                "resolution_weight": 0,
                "resolution_sum": 0.0,
                "max_resolution": None,
            },
        )
        resolved_count = _as_int(row["resolved"])
        acc["total"] += _as_int(row["total"])
        acc["active"] += _as_int(row["active"])
        acc["resolved"] += resolved_count
        acc["acknowledged"] += _as_int(row["acknowledged"])
        avg_resolution = _as_float(row["avg_resolution_seconds"])
        if resolved_count and avg_resolution is not None:
            acc["resolution_weight"] += resolved_count
            acc["resolution_sum"] += avg_resolution * resolved_count
        max_resolution = _as_int(row["max_resolution_seconds"], default=-1)
        if max_resolution >= 0 and (
            acc["max_resolution"] is None or max_resolution > acc["max_resolution"]
        ):
            acc["max_resolution"] = max_resolution

    result: list[AlertsRow] = []
    for key, acc in buckets.items():
        bucket, alert_type, truck_id, plate = _alerts_identity(key, acc, group_by)
        weight = acc["resolution_weight"]
        result.append(
            AlertsRow(
                bucket=bucket,
                alert_type=alert_type,
                truck_id=truck_id,
                truck_plate=plate,
                total=acc["total"],
                active=acc["active"],
                resolved=acc["resolved"],
                acknowledged=acc["acknowledged"],
                avg_resolution_seconds=(
                    _round(acc["resolution_sum"] / weight) if weight else None
                ),
                max_resolution_seconds=acc["max_resolution"],
            )
        )

    result.sort(key=_alerts_order)
    limited, truncated = _limit_rows(result, limit)

    summary_row = reports_repo.alerts_summary(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        alert_type=query.alert_type,
    )
    by_type_raw = summary_row["by_type"] or {}
    summary = AlertsSummary(
        total=_as_int(summary_row["total"]),
        active=_as_int(summary_row["active"]),
        resolved=_as_int(summary_row["resolved"]),
        acknowledged=_as_int(summary_row["acknowledged"]),
        by_type={str(key): _as_int(value) for key, value in by_type_raw.items()},
        avg_resolution_seconds=_round(summary_row["avg_resolution_seconds"]),
        p95_resolution_seconds=_round(summary_row["p95_resolution_seconds"]),
        max_resolution_seconds=(
            _as_int(summary_row["max_resolution_seconds"])
            if summary_row["max_resolution_seconds"] is not None
            else None
        ),
        door_alerts=_as_int(summary_row["door_alerts"]),
    )
    return summary, limited, truncated


def _alerts_key(row: Any, group_by: str) -> tuple[Any, ...]:
    if group_by == "day":
        return (row["bucket"],)
    if group_by == "type":
        return (row["alert_type"],)
    return (row["truck_id"],)


def _alerts_identity(
    key: tuple[Any, ...], acc: dict[str, Any], group_by: str
) -> tuple[date | None, str | None, int | None, str | None]:
    if group_by == "day":
        return key[0], None, None, None
    if group_by == "type":
        return None, key[0], None, None
    return None, None, key[0], acc["truck_plate"]


def _alerts_order(row: AlertsRow) -> tuple[Any, ...]:
    return (
        _sort_key(row.bucket),
        _sort_key(row.alert_type),
        _sort_key(row.truck_plate),
    )


def alerts(db: Session, query: Any) -> AlertsReportOut:
    resolved = resolve_range(query, "alerts")
    setting = settings_service.get_settings(db)
    cache_key = _cache_key("alerts", query, setting)
    cached = _from_cache(AlertsReportOut, cache_key)
    if cached is not None:
        return cached

    summary, rows, truncated = _alerts_payload(
        db, query, resolved, limit=query.row_limit
    )
    report = AlertsReportOut(
        meta=_meta(
            "alerts",
            query,
            resolved,
            row_limit=query.row_limit,
            truncated=truncated,
            warnings=[],
        ),
        summary=summary,
        rows=rows,
    )
    _store_cache(cache_key, report)
    return report


# --------------------------------------------------------------------------
# Viajes y entregas
# --------------------------------------------------------------------------


def _trips_payload(
    db: Session,
    query: Any,
    resolved: ResolvedRange,
    *,
    limit: int | None,
) -> tuple[TripsSummary, list[TripsRow], bool]:
    rows = reports_repo.trips_rows(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        driver_id=query.driver_id,
    )
    failure_grain = reports_repo.trips_failures_by_grain(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        driver_id=query.driver_id,
    )
    failures_by_key: dict[tuple[Any, ...], dict[str, int]] = {}
    for row in failure_grain:
        key = (row["bucket"], row["driver_id"], row["truck_id"])
        failures_by_key.setdefault(key, {})[str(row["reason"])] = _as_int(
            row["failure_count"]
        )

    group_by = query.group_by
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}

    for row in rows:
        key = _trips_key(row, group_by)
        acc = buckets.setdefault(
            key,
            {
                "bucket": row["bucket"],
                "driver_id": row["driver_id"],
                "driver_name": row["driver_name"],
                "truck_id": row["truck_id"],
                "truck_plate": row["truck_plate"],
                "trips": 0,
                "completed": 0,
                "in_progress": 0,
                "orders": 0,
                "delivered": 0,
                "failed": 0,
                "pending": 0,
                "trip_duration_weight": 0,
                "trip_duration_sum": 0.0,
                "order_duration_weight": 0,
                "order_duration_sum": 0.0,
                "failure_counts": {},
            },
        )
        completed = _as_int(row["completed_trips"])
        delivered = _as_int(row["delivered_orders"])
        acc["trips"] += _as_int(row["trips"])
        acc["completed"] += completed
        acc["in_progress"] += _as_int(row["in_progress_trips"])
        acc["orders"] += _as_int(row["orders"])
        acc["delivered"] += delivered
        acc["failed"] += _as_int(row["failed_orders"])
        acc["pending"] += _as_int(row["pending_orders"])
        trip_duration = _as_float(row["avg_trip_duration_seconds"])
        if completed and trip_duration is not None:
            acc["trip_duration_weight"] += completed
            acc["trip_duration_sum"] += trip_duration * completed
        order_duration = _as_float(row["avg_order_delivery_seconds"])
        if delivered and order_duration is not None:
            acc["order_duration_weight"] += delivered
            acc["order_duration_sum"] += order_duration * delivered
        for reason, count in failures_by_key.get(
            (row["bucket"], row["driver_id"], row["truck_id"]), {}
        ).items():
            acc["failure_counts"][reason] = acc["failure_counts"].get(reason, 0) + count

    result: list[TripsRow] = []
    for key, acc in buckets.items():
        bucket, driver_id, driver_name, truck_id, plate = _trips_identity(
            key, acc, group_by
        )
        top_failure = None
        if acc["failure_counts"]:
            top_failure = max(
                acc["failure_counts"].items(), key=lambda item: (item[1], item[0])
            )[0]
        result.append(
            TripsRow(
                bucket=bucket,
                driver_id=driver_id,
                driver_name=driver_name,
                truck_id=truck_id,
                truck_plate=plate,
                trips=acc["trips"],
                completed_trips=acc["completed"],
                in_progress_trips=acc["in_progress"],
                orders=acc["orders"],
                delivered_orders=acc["delivered"],
                failed_orders=acc["failed"],
                pending_orders=acc["pending"],
                delivery_rate_pct=(
                    _round(acc["delivered"] * 100.0 / acc["orders"])
                    if acc["orders"]
                    else None
                ),
                avg_trip_duration_seconds=(
                    _round(acc["trip_duration_sum"] / acc["trip_duration_weight"])
                    if acc["trip_duration_weight"]
                    else None
                ),
                avg_order_delivery_seconds=(
                    _round(acc["order_duration_sum"] / acc["order_duration_weight"])
                    if acc["order_duration_weight"]
                    else None
                ),
                top_failure_reason=top_failure,
            )
        )

    result.sort(key=_trips_order)
    limited, truncated = _limit_rows(result, limit)

    summary_row = reports_repo.trips_summary(
        db,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        driver_id=query.driver_id,
    )
    failure_rows = reports_repo.trips_failures(
        db,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        driver_id=query.driver_id,
    )
    summary = TripsSummary(
        trips=_as_int(summary_row["trips"]),
        completed_trips=_as_int(summary_row["completed_trips"]),
        in_progress_trips=_as_int(summary_row["in_progress_trips"]),
        orders=_as_int(summary_row["orders"]),
        delivered_orders=_as_int(summary_row["delivered_orders"]),
        failed_orders=_as_int(summary_row["failed_orders"]),
        pending_orders=_as_int(summary_row["pending_orders"]),
        delivery_rate_pct=_round(summary_row["delivery_rate_pct"]),
        avg_trip_duration_seconds=_round(summary_row["avg_trip_duration_seconds"]),
        avg_order_delivery_seconds=_round(summary_row["avg_order_delivery_seconds"]),
        top_failure_reasons=[
            FailureReasonOut(
                reason=str(row["reason"]),
                count=_as_int(row["failure_count"]),
            )
            for row in failure_rows
        ],
    )
    return summary, limited, truncated


def _trips_key(row: Any, group_by: str) -> tuple[Any, ...]:
    if group_by == "day":
        return (row["bucket"],)
    if group_by == "driver":
        return (row["driver_id"],)
    return (row["truck_id"],)


def _trips_identity(
    key: tuple[Any, ...], acc: dict[str, Any], group_by: str
) -> tuple[date | None, int | None, str | None, int | None, str | None]:
    if group_by == "day":
        return key[0], None, None, None, None
    if group_by == "driver":
        return None, key[0], acc["driver_name"], None, None
    return None, None, None, key[0], acc["truck_plate"]


def _trips_order(row: TripsRow) -> tuple[Any, ...]:
    return (
        _sort_key(row.bucket),
        _sort_key(row.driver_name),
        _sort_key(row.truck_plate),
    )


def trips(db: Session, query: Any) -> TripsReportOut:
    resolved = resolve_range(query, "trips")
    setting = settings_service.get_settings(db)
    cache_key = _cache_key("trips", query, setting)
    cached = _from_cache(TripsReportOut, cache_key)
    if cached is not None:
        return cached

    summary, rows, truncated = _trips_payload(
        db, query, resolved, limit=query.row_limit
    )
    report = TripsReportOut(
        meta=_meta(
            "trips",
            query,
            resolved,
            row_limit=query.row_limit,
            truncated=truncated,
            warnings=[],
        ),
        summary=summary,
        rows=rows,
    )
    _store_cache(cache_key, report)
    return report


# --------------------------------------------------------------------------
# Ingesta y conectividad
# --------------------------------------------------------------------------


def _ingestion_payload(
    db: Session,
    query: Any,
    resolved: ResolvedRange,
    *,
    limit: int | None,
) -> tuple[IngestionSummary, list[IngestionRow], bool]:
    setting = settings_service.get_settings(db)
    gap_threshold = query.gap_threshold_seconds or setting.offline_timeout_seconds
    interval = query.sampling_interval_seconds
    rows = reports_repo.ingestion_rows(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        device_id=query.device_id,
        gap_threshold_seconds=gap_threshold,
    )
    group_by = query.group_by
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}

    for row in rows:
        key = _ingestion_key(row, group_by)
        acc = buckets.setdefault(
            key,
            {
                "bucket": row["bucket"],
                "truck_id": row["truck_id"],
                "truck_plate": row["truck_plate"],
                "readings": 0,
                "first": None,
                "last": None,
                "gap_count": 0,
                "max_gap": None,
                "gap_total": 0,
                "door_events": 0,
                "door_open": 0,
                "window_seconds": 0,
            },
        )
        acc["readings"] += _as_int(row["readings"])
        first = row["first_reading_at"]
        last = row["last_reading_at"]
        if first is not None and (acc["first"] is None or first < acc["first"]):
            acc["first"] = first
        if last is not None and (acc["last"] is None or last > acc["last"]):
            acc["last"] = last
        acc["gap_count"] += _as_int(row["gap_count"])
        max_gap = _as_int(row["max_gap_seconds"], default=-1)
        if max_gap >= 0 and (acc["max_gap"] is None or max_gap > acc["max_gap"]):
            acc["max_gap"] = max_gap
        acc["gap_total"] += _as_int(row["gap_seconds_total"])
        acc["door_events"] += _as_int(row["door_events"])
        acc["door_open"] += _as_int(row["door_open_events"])
        acc["window_seconds"] += _as_int(row["window_seconds"])

    result: list[IngestionRow] = []
    for key, acc in buckets.items():
        bucket, truck_id, plate = _ingestion_identity(key, acc, group_by)
        completeness = None
        if interval and acc["window_seconds"]:
            expected = acc["readings"] * interval
            completeness = _round(min(100.0, expected * 100.0 / acc["window_seconds"]))
        result.append(
            IngestionRow(
                bucket=bucket,
                truck_id=truck_id,
                truck_plate=plate,
                readings=acc["readings"],
                first_reading_at=acc["first"],
                last_reading_at=acc["last"],
                gap_count=acc["gap_count"],
                max_gap_seconds=acc["max_gap"],
                gap_seconds_total=acc["gap_total"],
                door_events=acc["door_events"],
                door_open_events=acc["door_open"],
                completeness_pct=completeness,
            )
        )

    if query.include_empty and group_by == "truck":
        present = {row.truck_id for row in result}
        for truck in reports_repo.active_trucks(db, truck_id=query.truck_id):
            if truck["id"] in present:
                continue
            result.append(
                IngestionRow(
                    bucket=None,
                    truck_id=truck["id"],
                    truck_plate=truck["plate"],
                    readings=0,
                    gap_count=0,
                    gap_seconds_total=0,
                    door_events=0,
                    door_open_events=0,
                )
            )

    result.sort(key=_ingestion_order)
    limited, truncated = _limit_rows(result, limit)

    summary_row = reports_repo.ingestion_summary(
        db,
        tz=app_settings.app_timezone,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        device_id=query.device_id,
        gap_threshold_seconds=gap_threshold,
        sampling_interval_seconds=interval,
    )
    door_row = reports_repo.ingestion_door_summary(
        db,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
    )
    summary = IngestionSummary(
        trucks_with_data=_as_int(summary_row["trucks_with_data"]),
        devices_reporting=_as_int(summary_row["devices_reporting"]),
        readings=_as_int(summary_row["readings"]),
        first_reading_at=summary_row["first_reading_at"],
        last_reading_at=summary_row["last_reading_at"],
        gap_count=_as_int(summary_row["gap_count"]),
        max_gap_seconds=(
            _as_int(summary_row["max_gap_seconds"])
            if summary_row["max_gap_seconds"] is not None
            else None
        ),
        gap_seconds_total=_as_int(summary_row["gap_seconds_total"]),
        door_events=_as_int(door_row["door_events"]),
        door_open_events=_as_int(door_row["door_open_events"]),
        disconnection_alerts=reports_repo.ingestion_disconnection_alerts(
            db,
            start_utc=resolved.start_utc,
            end_utc=resolved.end_utc,
            truck_id=query.truck_id,
        ),
        completeness_pct=_round(summary_row["completeness_pct"]),
    )
    return summary, limited, truncated


def _ingestion_key(row: Any, group_by: str) -> tuple[Any, ...]:
    if group_by == "day":
        return (row["bucket"],)
    if group_by == "truck":
        return (row["truck_id"],)
    return (row["bucket"], row["truck_id"])


def _ingestion_identity(
    key: tuple[Any, ...], acc: dict[str, Any], group_by: str
) -> tuple[date | None, int | None, str | None]:
    if group_by == "day":
        return key[0], None, None
    if group_by == "truck":
        return None, key[0], acc["truck_plate"]
    return key[0], key[1], acc["truck_plate"]


def _ingestion_order(row: IngestionRow) -> tuple[Any, ...]:
    return (
        _sort_key(row.bucket),
        _sort_key(row.truck_plate),
    )


def ingestion(db: Session, query: Any) -> IngestionReportOut:
    resolved = resolve_range(query, "ingestion")
    setting = settings_service.get_settings(db)
    cache_key = _cache_key("ingestion", query, setting)
    cached = _from_cache(IngestionReportOut, cache_key)
    if cached is not None:
        return cached

    summary, rows, truncated = _ingestion_payload(
        db, query, resolved, limit=query.row_limit
    )
    warnings = [
        warning
        for warning in (_window_warning("ingestion", resolved),)
        if warning is not None
    ]
    if query.sampling_interval_seconds is None:
        warnings.append(
            ReportWarning(
                code="sampling_interval_missing",
                message=(
                    "Sin intervalo de muestreo no se puede calcular la "
                    "completitud de las lecturas."
                ),
            )
        )
    report = IngestionReportOut(
        meta=_meta(
            "ingestion",
            query,
            resolved,
            row_limit=query.row_limit,
            truncated=truncated,
            warnings=warnings,
        ),
        summary=summary,
        rows=rows,
    )
    _store_cache(cache_key, report)
    return report


# --------------------------------------------------------------------------
# Exportación CSV
# --------------------------------------------------------------------------


def _csv_cell(value: Any) -> str:
    """Convierte un valor a celda CSV y neutraliza fórmulas de hoja de cálculo."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "si" if value else "no"
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return str(value)
    text_value = str(value)
    if text_value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text_value}"
    return text_value


def _csv_stream(
    header: Iterable[str],
    rows: Iterable[Iterable[Any]],
    *,
    excel: bool = False,
) -> Iterator[bytes]:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\r\n")
    if excel:
        # Directiva que Excel interpreta para separar columnas aunque la
        # configuración regional use otro delimitador de lista.
        buffer.write("sep=,\r\n")
    writer.writerow(list(header))
    yield ("\ufeff" + buffer.getvalue()).encode("utf-8")
    buffer.seek(0)
    buffer.truncate(0)
    for row in rows:
        writer.writerow([_csv_cell(value) for value in row])
        yield buffer.getvalue().encode("utf-8")
        buffer.seek(0)
        buffer.truncate(0)


def _csv_response(
    filename: str,
    header: Iterable[str],
    rows: Iterable[Iterable[Any]],
    *,
    row_count: int,
    excel: bool = False,
) -> StreamingResponse:
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
        "X-Report-Rows": str(row_count),
    }
    return StreamingResponse(
        _csv_stream(header, rows, excel=excel),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


def _filename(report: str, resolved: ResolvedRange, extension: str = "csv") -> str:
    return (
        f"frostbase_{report}_{resolved.date_from.isoformat()}_"
        f"{resolved.date_to.isoformat()}.{extension}"
    )


COLD_CHAIN_CSV_HEADER = [
    "periodo",
    "camion_id",
    "placa",
    "lecturas",
    "lecturas_en_rango",
    "lecturas_fuera_rango",
    "porcentaje_en_rango",
    "temp_promedio_c",
    "temp_min_c",
    "temp_max_c",
    "humedad_promedio_pct",
    "humedad_min_pct",
    "humedad_max_pct",
    "primera_lectura",
    "ultima_lectura",
    "alertas_iniciadas",
]

ALERTS_CSV_HEADER = [
    "periodo",
    "tipo",
    "camion_id",
    "placa",
    "total",
    "activas",
    "resueltas",
    "reconocidas",
    "tiempo_medio_resolucion_s",
    "tiempo_max_resolucion_s",
]

TRIPS_CSV_HEADER = [
    "periodo",
    "conductor_id",
    "conductor",
    "camion_id",
    "placa",
    "viajes",
    "viajes_completados",
    "ordenes",
    "entregadas",
    "fallidas",
    "pendientes",
    "tasa_entrega_pct",
    "duracion_promedio_viaje_s",
    "motivo_fallo_principal",
]

INGESTION_CSV_HEADER = [
    "periodo",
    "camion_id",
    "placa",
    "lecturas",
    "primera_lectura",
    "ultima_lectura",
    "huecos",
    "hueco_maximo_s",
    "segundos_hueco_total",
    "eventos_puerta",
    "aperturas_puerta",
    "completitud_pct",
]

READINGS_CSV_HEADER = [
    "recibido_en",
    "leido_en",
    "camion_id",
    "placa",
    "dispositivo",
    "temperatura_c",
    "humedad_pct",
    "latitud",
    "longitud",
    "en_rango",
]


def _ensure_export_size(count: int) -> None:
    if count > app_settings.report_max_export_rows:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"El reporte excede {app_settings.report_max_export_rows} filas; "
                "reduce el rango o filtra por camión"
            ),
        )


def cold_chain_csv(db: Session, query: Any) -> StreamingResponse:
    resolved = resolve_range(query, "cold-chain")
    _summary, rows, _truncated = _cold_chain_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    return _csv_response(
        _filename("cadena-frio", resolved),
        COLD_CHAIN_CSV_HEADER,
        (
            [
                row.bucket,
                row.truck_id,
                row.truck_plate,
                row.readings,
                row.readings_in_range,
                row.readings_out_of_range,
                row.in_range_pct,
                row.temperature_avg,
                row.temperature_min,
                row.temperature_max,
                row.humidity_avg,
                row.humidity_min,
                row.humidity_max,
                row.first_reading_at,
                row.last_reading_at,
                row.alerts_started,
            ]
            for row in rows
        ),
        row_count=len(rows),
        excel=query.excel,
    )


def alerts_csv(db: Session, query: Any) -> StreamingResponse:
    resolved = resolve_range(query, "alerts")
    _summary, rows, _truncated = _alerts_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    return _csv_response(
        _filename("alertas", resolved),
        ALERTS_CSV_HEADER,
        (
            [
                row.bucket,
                row.alert_type,
                row.truck_id,
                row.truck_plate,
                row.total,
                row.active,
                row.resolved,
                row.acknowledged,
                row.avg_resolution_seconds,
                row.max_resolution_seconds,
            ]
            for row in rows
        ),
        row_count=len(rows),
        excel=query.excel,
    )


def trips_csv(db: Session, query: Any) -> StreamingResponse:
    resolved = resolve_range(query, "trips")
    _summary, rows, _truncated = _trips_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    return _csv_response(
        _filename("viajes", resolved),
        TRIPS_CSV_HEADER,
        (
            [
                row.bucket,
                row.driver_id,
                row.driver_name,
                row.truck_id,
                row.truck_plate,
                row.trips,
                row.completed_trips,
                row.orders,
                row.delivered_orders,
                row.failed_orders,
                row.pending_orders,
                row.delivery_rate_pct,
                row.avg_trip_duration_seconds,
                row.top_failure_reason,
            ]
            for row in rows
        ),
        row_count=len(rows),
        excel=query.excel,
    )


def ingestion_csv(db: Session, query: Any) -> StreamingResponse:
    resolved = resolve_range(query, "ingestion")
    _summary, rows, _truncated = _ingestion_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    return _csv_response(
        _filename("ingesta", resolved),
        INGESTION_CSV_HEADER,
        (
            [
                row.bucket,
                row.truck_id,
                row.truck_plate,
                row.readings,
                row.first_reading_at,
                row.last_reading_at,
                row.gap_count,
                row.max_gap_seconds,
                row.gap_seconds_total,
                row.door_events,
                row.door_open_events,
                row.completeness_pct,
            ]
            for row in rows
        ),
        row_count=len(rows),
        excel=query.excel,
    )


def readings_csv(db: Session, query: Any) -> StreamingResponse:
    resolved = resolve_range(query, "readings")
    setting = settings_service.get_settings(db)
    count = reports_repo.readings_count(
        db,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        device_id=query.device_id,
    )
    _ensure_export_size(count)

    def rows() -> Iterator[list[Any]]:
        # Sesión propia: el generador se consume después de que termine la
        # petición y la sesión del endpoint ya puede estar cerrada.
        with SessionLocal() as stream_db:
            for row in reports_repo.readings_stream(
                stream_db,
                start_utc=resolved.start_utc,
                end_utc=resolved.end_utc,
                truck_id=query.truck_id,
                device_id=query.device_id,
                global_temp_min=setting.temperature_min,
                global_temp_max=setting.temperature_max,
                global_hum_min=setting.humidity_min,
                global_hum_max=setting.humidity_max,
            ):
                yield [
                    row["received_at"],
                    row["reading_timestamp"],
                    row["truck_id"],
                    row["truck_plate"],
                    row["device_identifier"],
                    row["temperature"],
                    row["humidity"],
                    row["latitude"],
                    row["longitude"],
                    row["en_rango"],
                ]

    return _csv_response(
        _filename("lecturas", resolved),
        READINGS_CSV_HEADER,
        rows(),
        row_count=count,
        excel=query.excel,
    )


# --------------------------------------------------------------------------
# Exportación XLSX
# --------------------------------------------------------------------------


def _xlsx_meta(title: str, query: Any, resolved: ResolvedRange) -> report_xlsx.XlsxMeta:
    return report_xlsx.XlsxMeta(
        title=title,
        date_from=resolved.date_from,
        date_to=resolved.date_to,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        group_by=getattr(query, "group_by", "") or "",
    )


def cold_chain_xlsx(db: Session, query: Any) -> Response:
    resolved = resolve_range(query, "cold-chain")
    summary, rows, _truncated = _cold_chain_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    content = report_xlsx.cold_chain_workbook(
        _xlsx_meta("Cadena de frío", query, resolved), summary, rows
    )
    return report_xlsx.response(
        _filename("cadena-frio", resolved, "xlsx"),
        content,
        row_count=len(rows),
    )


def alerts_xlsx(db: Session, query: Any) -> Response:
    resolved = resolve_range(query, "alerts")
    summary, rows, _truncated = _alerts_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    content = report_xlsx.alerts_workbook(
        _xlsx_meta("Alertas", query, resolved), summary, rows
    )
    return report_xlsx.response(
        _filename("alertas", resolved, "xlsx"),
        content,
        row_count=len(rows),
    )


def trips_xlsx(db: Session, query: Any) -> Response:
    resolved = resolve_range(query, "trips")
    summary, rows, _truncated = _trips_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    content = report_xlsx.trips_workbook(
        _xlsx_meta("Viajes y entregas", query, resolved), summary, rows
    )
    return report_xlsx.response(
        _filename("viajes", resolved, "xlsx"),
        content,
        row_count=len(rows),
    )


def ingestion_xlsx(db: Session, query: Any) -> Response:
    resolved = resolve_range(query, "ingestion")
    summary, rows, _truncated = _ingestion_payload(db, query, resolved, limit=None)
    _ensure_export_size(len(rows))
    content = report_xlsx.ingestion_workbook(
        _xlsx_meta("Ingesta y conectividad", query, resolved), summary, rows
    )
    return report_xlsx.response(
        _filename("ingesta", resolved, "xlsx"),
        content,
        row_count=len(rows),
    )


def readings_xlsx(db: Session, query: Any) -> Response:
    resolved = resolve_range(query, "readings")
    setting = settings_service.get_settings(db)
    count = reports_repo.readings_count(
        db,
        start_utc=resolved.start_utc,
        end_utc=resolved.end_utc,
        truck_id=query.truck_id,
        device_id=query.device_id,
    )
    _ensure_export_size(count)

    def rows() -> Iterator[list[Any]]:
        with SessionLocal() as stream_db:
            for row in reports_repo.readings_stream(
                stream_db,
                start_utc=resolved.start_utc,
                end_utc=resolved.end_utc,
                truck_id=query.truck_id,
                device_id=query.device_id,
                global_temp_min=setting.temperature_min,
                global_temp_max=setting.temperature_max,
                global_hum_min=setting.humidity_min,
                global_hum_max=setting.humidity_max,
            ):
                yield [
                    row["received_at"],
                    row["reading_timestamp"],
                    row["truck_id"],
                    row["truck_plate"],
                    row["device_identifier"],
                    row["temperature"],
                    row["humidity"],
                    row["latitude"],
                    row["longitude"],
                    row["en_rango"],
                ]

    content = report_xlsx.readings_workbook(
        _xlsx_meta("Lecturas detalladas", query, resolved), count, rows()
    )
    return report_xlsx.response(
        _filename("lecturas", resolved, "xlsx"),
        content,
        row_count=count,
    )
