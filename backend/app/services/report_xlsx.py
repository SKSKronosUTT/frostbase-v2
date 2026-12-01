"""Generación de libros XLSX para los reportes.

Se separa de ``report_service`` para mantener el servicio de agregación
centrado en datos y esta capa centrada en presentación. Los libros incluyen
hoja de resumen, hoja de datos, encabezados con estilo, anchos de columna,
filtros y formatos numéricos/fechas.
"""

import io
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from app.core.config import settings as app_settings
from app.schemas.report import (
    AlertsRow,
    AlertsSummary,
    ColdChainRow,
    ColdChainSummary,
    IngestionRow,
    IngestionSummary,
    TripsRow,
    TripsSummary,
)

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COUNT_FORMAT = "#,##0"
DECIMAL_FORMAT = "0.0"
PERCENT_FORMAT = '0.0"%"'
SECONDS_FORMAT = '#,##0" s"'
DATE_FORMAT = "yyyy-mm-dd"
DATETIME_FORMAT = "yyyy-mm-dd hh:mm"
COORD_FORMAT = "0.000000"

_HEADER_FILL = PatternFill("solid", fgColor="033E8C")
_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_TITLE_FONT = Font(bold=True, color="FFFFFF", size=15)
_SUBTITLE_FONT = Font(italic=True, color="5A6B7B", size=10)
_LABEL_FONT = Font(bold=True, color="0B1426")
_SECTION_FILL = PatternFill("solid", fgColor="E8F0FA")
_ROW_FILL = PatternFill("solid", fgColor="F5F8FC")
_THIN_BORDER = Border(
    left=Side(style="thin", color="D5DEE8"),
    right=Side(style="thin", color="D5DEE8"),
    top=Side(style="thin", color="D5DEE8"),
    bottom=Side(style="thin", color="D5DEE8"),
)

ALERT_TYPE_LABELS = {
    "temperatura": "Temperatura",
    "humedad": "Humedad",
    "desconexion": "Desconexión",
    "puerta": "Puerta",
}


@dataclass(frozen=True)
class XlsxMeta:
    title: str
    date_from: date
    date_to: date
    start_utc: datetime
    end_utc: datetime
    truck_id: int | None
    group_by: str


@dataclass(frozen=True)
class XlsxColumn:
    header: str
    width: int
    number_format: str | None = None


COLD_CHAIN_COLUMNS = [
    XlsxColumn("Periodo", 12, DATE_FORMAT),
    XlsxColumn("Camión", 16),
    XlsxColumn("Lecturas", 10, COUNT_FORMAT),
    XlsxColumn("En rango", 10, COUNT_FORMAT),
    XlsxColumn("Fuera de rango", 13, COUNT_FORMAT),
    XlsxColumn("% en rango", 12, PERCENT_FORMAT),
    XlsxColumn("Temp. prom. (°C)", 14, DECIMAL_FORMAT),
    XlsxColumn("Temp. mín. (°C)", 14, DECIMAL_FORMAT),
    XlsxColumn("Temp. máx. (°C)", 14, DECIMAL_FORMAT),
    XlsxColumn("Hum. prom. (%)", 14, DECIMAL_FORMAT),
    XlsxColumn("Hum. mín. (%)", 14, DECIMAL_FORMAT),
    XlsxColumn("Hum. máx. (%)", 14, DECIMAL_FORMAT),
    XlsxColumn("Primera lectura", 20, DATETIME_FORMAT),
    XlsxColumn("Última lectura", 20, DATETIME_FORMAT),
    XlsxColumn("Alertas", 10, COUNT_FORMAT),
]

ALERTS_COLUMNS = [
    XlsxColumn("Periodo", 12, DATE_FORMAT),
    XlsxColumn("Tipo", 16),
    XlsxColumn("Camión", 16),
    XlsxColumn("Total", 10, COUNT_FORMAT),
    XlsxColumn("Activas", 10, COUNT_FORMAT),
    XlsxColumn("Resueltas", 11, COUNT_FORMAT),
    XlsxColumn("Reconocidas", 12, COUNT_FORMAT),
    XlsxColumn("T. medio (s)", 13, SECONDS_FORMAT),
    XlsxColumn("T. máximo (s)", 14, SECONDS_FORMAT),
]

TRIPS_COLUMNS = [
    XlsxColumn("Periodo", 12, DATE_FORMAT),
    XlsxColumn("Conductor", 26),
    XlsxColumn("Camión", 16),
    XlsxColumn("Viajes", 9, COUNT_FORMAT),
    XlsxColumn("Completados", 12, COUNT_FORMAT),
    XlsxColumn("En curso", 10, COUNT_FORMAT),
    XlsxColumn("Órdenes", 10, COUNT_FORMAT),
    XlsxColumn("Entregadas", 12, COUNT_FORMAT),
    XlsxColumn("Fallidas", 10, COUNT_FORMAT),
    XlsxColumn("Pendientes", 11, COUNT_FORMAT),
    XlsxColumn("% entrega", 11, PERCENT_FORMAT),
    XlsxColumn("Duración media (s)", 18, SECONDS_FORMAT),
    XlsxColumn("Entrega media (s)", 18, SECONDS_FORMAT),
    XlsxColumn("Motivo de fallo", 34),
]

INGESTION_COLUMNS = [
    XlsxColumn("Periodo", 12, DATE_FORMAT),
    XlsxColumn("Camión", 16),
    XlsxColumn("Lecturas", 10, COUNT_FORMAT),
    XlsxColumn("Primera lectura", 20, DATETIME_FORMAT),
    XlsxColumn("Última lectura", 20, DATETIME_FORMAT),
    XlsxColumn("Huecos", 10, COUNT_FORMAT),
    XlsxColumn("Hueco máximo (s)", 17, SECONDS_FORMAT),
    XlsxColumn("Tiempo en hueco (s)", 19, SECONDS_FORMAT),
    XlsxColumn("Eventos de puerta", 17, COUNT_FORMAT),
    XlsxColumn("Aperturas", 11, COUNT_FORMAT),
    XlsxColumn("Completitud", 12, PERCENT_FORMAT),
]

READINGS_COLUMNS = [
    XlsxColumn("Recibido", 20, DATETIME_FORMAT),
    XlsxColumn("Leído", 20, DATETIME_FORMAT),
    XlsxColumn("Camión ID", 11, COUNT_FORMAT),
    XlsxColumn("Placa", 16),
    XlsxColumn("Dispositivo", 20),
    XlsxColumn("Temperatura (°C)", 16, DECIMAL_FORMAT),
    XlsxColumn("Humedad (%)", 14, DECIMAL_FORMAT),
    XlsxColumn("Latitud", 14, COORD_FORMAT),
    XlsxColumn("Longitud", 14, COORD_FORMAT),
    XlsxColumn("En rango", 11),
]


def _value(value: Any) -> Any:
    """openpyxl no admite datetimes con tz ni Decimal."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        return value.astimezone(app_settings.tz).replace(tzinfo=None)
    if isinstance(value, Decimal):
        return float(value)
    return value


def _period(value: date | str | None) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    return None


def _truck_label(group_by: str) -> str:
    return "Sin camión" if group_by == "truck" else "Todos"


def _summary_sheet(
    ws: Any,
    meta: XlsxMeta,
    items: list[tuple[str, Any, str | None]],
) -> None:
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 36
    ws.column_dimensions["B"].width = 74

    ws.merge_cells("A1:B1")
    ws["A1"] = meta.title
    ws["A1"].font = _TITLE_FONT
    ws["A1"].fill = _HEADER_FILL
    ws["A1"].alignment = Alignment(vertical="center")
    ws["B1"].fill = _HEADER_FILL
    ws.row_dimensions[1].height = 30

    ws["A2"] = "Generado por FrostBase"
    ws["A2"].font = _SUBTITLE_FONT

    metadata = [
        ("Generado", datetime.now(app_settings.tz).strftime("%Y-%m-%d %H:%M")),
        ("Zona horaria", app_settings.app_timezone),
        (
            "Rango local",
            f"{meta.date_from.isoformat()} a {meta.date_to.isoformat()}",
        ),
        (
            "Rango UTC",
            f"{meta.start_utc.isoformat()} a {meta.end_utc.isoformat()}",
        ),
        ("Camión", "Todos" if meta.truck_id is None else str(meta.truck_id)),
        ("Agrupación", meta.group_by or "—"),
    ]
    row = 4
    for label, value in metadata:
        ws.cell(row=row, column=1, value=label).font = _LABEL_FONT
        ws.cell(row=row, column=2, value=value)
        ws.cell(row=row, column=1).border = _THIN_BORDER
        ws.cell(row=row, column=2).border = _THIN_BORDER
        row += 1

    row += 1
    ws.cell(row=row, column=1, value="Resumen")
    ws.cell(row=row, column=2, value="")
    ws.cell(row=row, column=1).font = _LABEL_FONT
    ws.cell(row=row, column=1).fill = _SECTION_FILL
    ws.cell(row=row, column=2).fill = _SECTION_FILL
    row += 1
    for label, value, number_format in items:
        label_cell = ws.cell(row=row, column=1, value=label)
        label_cell.font = _LABEL_FONT
        label_cell.border = _THIN_BORDER
        value_cell = ws.cell(row=row, column=2, value=_value(value))
        value_cell.border = _THIN_BORDER
        value_cell.alignment = Alignment(wrap_text=True, vertical="top")
        if number_format is not None and value is not None:
            value_cell.number_format = number_format
        row += 1


def _data_sheet(
    ws: Any,
    meta: XlsxMeta,
    columns: list[XlsxColumn],
    rows: list[list[Any]],
) -> None:
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A5"
    last_col = get_column_letter(len(columns))
    last_row = 4 + len(rows)

    ws.merge_cells(f"A1:{last_col}1")
    ws["A1"] = meta.title
    ws["A1"].font = _TITLE_FONT
    ws["A1"].fill = _HEADER_FILL
    ws["A1"].alignment = Alignment(vertical="center")
    for index in range(2, len(columns) + 1):
        ws.cell(row=1, column=index).fill = _HEADER_FILL
    ws.row_dimensions[1].height = 28

    ws.merge_cells(f"A2:{last_col}2")
    ws["A2"] = (
        f"Rango: {meta.date_from.isoformat()} a {meta.date_to.isoformat()} "
        f"· Zona horaria: {app_settings.app_timezone}"
    )
    ws["A2"].font = _SUBTITLE_FONT
    ws.row_dimensions[2].height = 18

    for index, column in enumerate(columns, start=1):
        header = ws.cell(row=4, column=index, value=column.header)
        header.font = _HEADER_FONT
        header.fill = _HEADER_FILL
        header.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        header.border = _THIN_BORDER
        ws.column_dimensions[get_column_letter(index)].width = column.width
    ws.row_dimensions[4].height = 28

    for row_index, values in enumerate(rows, start=5):
        for column_index, (value, column) in enumerate(
            zip(values, columns, strict=False), start=1
        ):
            cell = ws.cell(row=row_index, column=column_index, value=_value(value))
            cell.border = _THIN_BORDER
            cell.alignment = Alignment(vertical="center", wrap_text=False)
            if column.number_format is not None and value is not None:
                cell.number_format = column.number_format
            if row_index % 2 == 0:
                cell.fill = _ROW_FILL

    ws.auto_filter.ref = f"A4:{last_col}{max(4, last_row)}"
    ws.print_title_rows = "4:4"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)


def _workbook(
    meta: XlsxMeta,
    items: list[tuple[str, Any, str | None]],
    columns: list[XlsxColumn],
    rows: list[list[Any]],
) -> bytes:
    workbook = Workbook()
    summary_ws = workbook.active
    summary_ws.title = "Resumen"
    _summary_sheet(summary_ws, meta, items)
    data_ws = workbook.create_sheet("Datos")
    _data_sheet(data_ws, meta, columns, rows)
    workbook.properties.title = meta.title
    workbook.properties.creator = "FrostBase"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def response(filename: str, content: bytes, *, row_count: int) -> Response:
    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Report-Rows": str(row_count),
        },
    )


# --------------------------------------------------------------------------
# Filas y resúmenes por reporte
# --------------------------------------------------------------------------


def _cold_chain_rows(rows: list[ColdChainRow], group_by: str) -> list[list[Any]]:
    return [
        [
            _period(row.bucket),
            row.truck_plate or _truck_label(group_by),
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
    ]


def _alerts_rows(rows: list[AlertsRow], group_by: str) -> list[list[Any]]:
    return [
        [
            _period(row.bucket),
            ALERT_TYPE_LABELS.get(row.alert_type or "", row.alert_type or "Todos"),
            row.truck_plate or _truck_label(group_by),
            row.total,
            row.active,
            row.resolved,
            row.acknowledged,
            row.avg_resolution_seconds,
            row.max_resolution_seconds,
        ]
        for row in rows
    ]


def _trips_rows(rows: list[TripsRow]) -> list[list[Any]]:
    return [
        [
            _period(row.bucket),
            row.driver_name or "Todos",
            row.truck_plate or "Todos",
            row.trips,
            row.completed_trips,
            row.in_progress_trips,
            row.orders,
            row.delivered_orders,
            row.failed_orders,
            row.pending_orders,
            row.delivery_rate_pct,
            row.avg_trip_duration_seconds,
            row.avg_order_delivery_seconds,
            row.top_failure_reason or "—",
        ]
        for row in rows
    ]


def _ingestion_rows(rows: list[IngestionRow], group_by: str) -> list[list[Any]]:
    return [
        [
            _period(row.bucket),
            row.truck_plate or _truck_label(group_by),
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
    ]


def _cold_chain_items(
    summary: ColdChainSummary,
) -> list[tuple[str, Any, str | None]]:
    return [
        ("Lecturas", summary.readings, COUNT_FORMAT),
        ("Lecturas en rango", summary.readings_in_range, COUNT_FORMAT),
        ("Lecturas fuera de rango", summary.readings_out_of_range, COUNT_FORMAT),
        ("% en rango", summary.in_range_pct, PERCENT_FORMAT),
        ("Temperatura promedio (°C)", summary.temperature_avg, DECIMAL_FORMAT),
        ("Temperatura mínima (°C)", summary.temperature_min, DECIMAL_FORMAT),
        ("Temperatura máxima (°C)", summary.temperature_max, DECIMAL_FORMAT),
        ("Humedad promedio (%)", summary.humidity_avg, DECIMAL_FORMAT),
        ("Humedad mínima (%)", summary.humidity_min, DECIMAL_FORMAT),
        ("Humedad máxima (%)", summary.humidity_max, DECIMAL_FORMAT),
        ("Camiones con datos", summary.trucks_with_data, COUNT_FORMAT),
        (
            "Camiones con umbrales propios",
            summary.trucks_with_overrides,
            COUNT_FORMAT,
        ),
        ("Alertas iniciadas", summary.alerts_started, COUNT_FORMAT),
        (
            "Rango permitido de temperatura",
            f"{summary.thresholds.temperature_min} a "
            f"{summary.thresholds.temperature_max} °C",
            None,
        ),
        (
            "Rango permitido de humedad",
            f"{summary.thresholds.humidity_min} a {summary.thresholds.humidity_max} %",
            None,
        ),
    ]


def _alerts_items(
    summary: AlertsSummary,
) -> list[tuple[str, Any, str | None]]:
    items: list[tuple[str, Any, str | None]] = [
        ("Total de alertas", summary.total, COUNT_FORMAT),
        ("Activas", summary.active, COUNT_FORMAT),
        ("Resueltas", summary.resolved, COUNT_FORMAT),
        ("Reconocidas", summary.acknowledged, COUNT_FORMAT),
        ("Alertas de puerta", summary.door_alerts, COUNT_FORMAT),
        (
            "Tiempo medio de resolución (s)",
            summary.avg_resolution_seconds,
            SECONDS_FORMAT,
        ),
        (
            "P95 de resolución (s)",
            summary.p95_resolution_seconds,
            SECONDS_FORMAT,
        ),
        (
            "Resolución máxima (s)",
            summary.max_resolution_seconds,
            SECONDS_FORMAT,
        ),
    ]
    for alert_type, count in sorted(summary.by_type.items()):
        label = ALERT_TYPE_LABELS.get(alert_type, alert_type)
        items.append((f"Alertas de {label}", count, COUNT_FORMAT))
    return items


def _trips_items(
    summary: TripsSummary,
) -> list[tuple[str, Any, str | None]]:
    items: list[tuple[str, Any, str | None]] = [
        ("Viajes", summary.trips, COUNT_FORMAT),
        ("Viajes completados", summary.completed_trips, COUNT_FORMAT),
        ("Viajes en curso", summary.in_progress_trips, COUNT_FORMAT),
        ("Órdenes", summary.orders, COUNT_FORMAT),
        ("Órdenes entregadas", summary.delivered_orders, COUNT_FORMAT),
        ("Órdenes fallidas", summary.failed_orders, COUNT_FORMAT),
        ("Órdenes pendientes", summary.pending_orders, COUNT_FORMAT),
        ("Tasa de entrega", summary.delivery_rate_pct, PERCENT_FORMAT),
        (
            "Duración media de viaje (s)",
            summary.avg_trip_duration_seconds,
            SECONDS_FORMAT,
        ),
        (
            "Entrega media de orden (s)",
            summary.avg_order_delivery_seconds,
            SECONDS_FORMAT,
        ),
    ]
    for reason in summary.top_failure_reasons:
        items.append((f"Fallo: {reason.reason}", reason.count, COUNT_FORMAT))
    return items


def _ingestion_items(
    summary: IngestionSummary,
) -> list[tuple[str, Any, str | None]]:
    return [
        ("Lecturas", summary.readings, COUNT_FORMAT),
        ("Camiones con datos", summary.trucks_with_data, COUNT_FORMAT),
        ("Dispositivos reportando", summary.devices_reporting, COUNT_FORMAT),
        ("Huecos", summary.gap_count, COUNT_FORMAT),
        ("Hueco máximo (s)", summary.max_gap_seconds, SECONDS_FORMAT),
        (
            "Tiempo total en hueco (s)",
            summary.gap_seconds_total,
            SECONDS_FORMAT,
        ),
        ("Eventos de puerta", summary.door_events, COUNT_FORMAT),
        ("Aperturas de puerta", summary.door_open_events, COUNT_FORMAT),
        ("Alertas de desconexión", summary.disconnection_alerts, COUNT_FORMAT),
        ("Completitud", summary.completeness_pct, PERCENT_FORMAT),
    ]


def cold_chain_workbook(
    meta: XlsxMeta, summary: ColdChainSummary, rows: list[ColdChainRow]
) -> bytes:
    return _workbook(
        meta,
        _cold_chain_items(summary),
        COLD_CHAIN_COLUMNS,
        _cold_chain_rows(rows, meta.group_by),
    )


def alerts_workbook(
    meta: XlsxMeta, summary: AlertsSummary, rows: list[AlertsRow]
) -> bytes:
    return _workbook(
        meta,
        _alerts_items(summary),
        ALERTS_COLUMNS,
        _alerts_rows(rows, meta.group_by),
    )


def trips_workbook(
    meta: XlsxMeta, summary: TripsSummary, rows: list[TripsRow]
) -> bytes:
    return _workbook(
        meta,
        _trips_items(summary),
        TRIPS_COLUMNS,
        _trips_rows(rows),
    )


def ingestion_workbook(
    meta: XlsxMeta, summary: IngestionSummary, rows: list[IngestionRow]
) -> bytes:
    return _workbook(
        meta,
        _ingestion_items(summary),
        INGESTION_COLUMNS,
        _ingestion_rows(rows, meta.group_by),
    )


def readings_workbook(meta: XlsxMeta, count: int, rows: Iterable[list[Any]]) -> bytes:
    """Modo write-only: no carga 100 000 lecturas en memoria."""
    workbook = Workbook(write_only=True)
    ws = workbook.create_sheet("Datos")
    ws.sheet_view.showGridLines = False
    ws.freeze_panes = "A5"
    last_col = get_column_letter(len(READINGS_COLUMNS))
    ws.auto_filter.ref = f"A4:{last_col}{max(4, count + 4)}"

    title_cells: list[Any] = []
    for index in range(len(READINGS_COLUMNS)):
        cell = WriteOnlyCell(ws, value="Lecturas detalladas" if index == 0 else None)
        cell.fill = _HEADER_FILL
        if index == 0:
            cell.font = _TITLE_FONT
            cell.alignment = Alignment(vertical="center")
        title_cells.append(cell)
    ws.append(title_cells)

    subtitle = WriteOnlyCell(
        ws,
        value=(
            f"Rango: {meta.date_from.isoformat()} a "
            f"{meta.date_to.isoformat()} · Zona horaria: "
            f"{app_settings.app_timezone} · {count} lecturas"
        ),
    )
    subtitle.font = _SUBTITLE_FONT
    ws.append([subtitle])
    ws.append([])

    header_cells: list[Any] = []
    for column in READINGS_COLUMNS:
        cell = WriteOnlyCell(ws, value=column.header)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        cell.border = _THIN_BORDER
        header_cells.append(cell)
    ws.append(header_cells)

    for index, column in enumerate(READINGS_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(index)].width = column.width

    for values in rows:
        cells: list[Any] = []
        for value, column in zip(values, READINGS_COLUMNS, strict=False):
            if column.number_format is not None and value is not None:
                cell = WriteOnlyCell(ws, value=_value(value))
                cell.number_format = column.number_format
                cells.append(cell)
            else:
                cells.append(_value(value))
        ws.append(cells)

    workbook.properties.title = "Lecturas detalladas"
    workbook.properties.creator = "FrostBase"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
