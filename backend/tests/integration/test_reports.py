"""Contrato de los reportes administrativos.

Cubre autenticación, validación de rango, agregación por día/camión, rollup,
resúmenes, exportación CSV y la frontera de zona horaria local.
"""

from datetime import UTC, datetime, time, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.alert import Alert
from app.models.door_event import DoorEvent
from app.models.reading import Reading
from app.models.trip import Trip, TripOrder


def _today() -> str:
    return datetime.now(settings.tz).date().isoformat()


def _local_datetime(days_ago: int, hour: int, minute: int = 0) -> datetime:
    """Instante UTC correspondiente a una hora local de hace N días."""
    tz = ZoneInfo(settings.app_timezone)
    local_day = datetime.now(tz).date() - timedelta(days=days_ago)
    local = datetime.combine(local_day, time(hour, minute), tzinfo=tz)
    return local.astimezone(UTC)


def _reading(
    *,
    device_id: int,
    truck_id: int,
    timestamp: datetime,
    temperature: float = -2.0,
    humidity: float = 80.0,
) -> Reading:
    return Reading(
        device_id=device_id,
        truck_id=truck_id,
        temperature=temperature,
        humidity=humidity,
        latitude=32.51,
        longitude=-117.03,
        reading_timestamp=timestamp,
        received_at=timestamp,
    )


def _seed_readings(
    device_id: int,
    truck_id: int,
    values: list[tuple[datetime, float, float]],
) -> None:
    with SessionLocal() as db:
        for timestamp, temperature, humidity in values:
            db.add(
                _reading(
                    device_id=device_id,
                    truck_id=truck_id,
                    timestamp=timestamp,
                    temperature=temperature,
                    humidity=humidity,
                )
            )
        db.commit()


@pytest.fixture
def admin_session(client, login):
    response = login()
    assert response.status_code == 200
    return client


def test_reports_require_admin(client, login):
    assert client.get("/api/v1/reports/catalog").status_code == 401
    assert login().status_code == 200
    catalog = client.get("/api/v1/reports/catalog")
    assert catalog.status_code == 200
    body = catalog.json()
    assert body["timezone"] == settings.app_timezone
    assert {item["key"] for item in body["reports"]} == {
        "cold-chain",
        "alerts",
        "trips",
        "ingestion",
        "readings",
    }
    assert all("xlsx" in item["export_formats"] for item in body["reports"])


def test_reports_reject_driver(client, login, create_driver):
    _, email, password = create_driver(email="reportes.conductor@test.local")
    driver_login = login(email, password)
    assert driver_login.status_code == 200
    response = client.get("/api/v1/reports/catalog")
    assert response.status_code == 403
    assert response.json()["detail"] == "Acceso solo para administradores"


def test_report_range_validation(admin_session):
    response = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": "2026-11-02", "date_to": "2026-11-01"},
    )
    assert response.status_code == 422
    assert "posterior" in response.json()["detail"]

    too_wide = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": "2026-01-01", "date_to": "2026-06-01"},
    )
    assert too_wide.status_code == 422
    assert "rango máximo" in too_wide.json()["detail"]


def test_cold_chain_summary_and_grouping(admin_session, create_truck, create_device):
    truck_id = create_truck(plate="REP-TRUCK-1")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-001")
    today = _today()
    _seed_readings(
        device_pk,
        truck_id,
        [
            (_local_datetime(0, 8), -2.0, 80.0),
            (_local_datetime(0, 9), -3.0, 79.0),
            (_local_datetime(0, 10), 2.0, 80.0),
        ],
    )

    response = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": today, "date_to": today, "group_by": "day_truck"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["readings"] == 3
    assert body["summary"]["readings_in_range"] == 2
    assert body["summary"]["readings_out_of_range"] == 1
    assert body["summary"]["in_range_pct"] == 66.7
    assert len(body["rows"]) == 1
    row = body["rows"][0]
    assert row["bucket"] == today
    assert row["truck_plate"] == "REP-TRUCK-1"
    assert row["readings"] == 3

    by_day = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": today, "date_to": today, "group_by": "day"},
    ).json()
    assert by_day["rows"][0]["truck_id"] is None
    assert by_day["rows"][0]["bucket"] == today

    by_truck = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": today, "date_to": today, "group_by": "truck"},
    ).json()
    assert by_truck["rows"][0]["bucket"] is None
    assert by_truck["rows"][0]["truck_id"] == truck_id


def test_cold_chain_truncation_and_include_empty(
    admin_session, create_truck, create_device
):
    truck_a = create_truck(plate="REP-TRUNC-A")
    device_a, _, _ = create_device(truck_a, device_id="ESP32-REP-A")
    create_truck(plate="REP-EMPTY-B")
    _seed_readings(
        device_a,
        truck_a,
        [
            (_local_datetime(1, 8), -2.0, 80.0),
            (_local_datetime(0, 8), -2.0, 80.0),
        ],
    )
    date_from = _local_datetime(1, 8).date().isoformat()
    date_to = _today()

    response = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={
            "date_from": date_from,
            "date_to": date_to,
            "group_by": "day_truck",
            "row_limit": 1,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["truncated"] is True
    assert len(body["rows"]) == 1
    assert body["summary"]["readings"] == 2

    empty = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={
            "date_from": date_from,
            "date_to": date_to,
            "group_by": "truck",
            "include_empty": "true",
        },
    ).json()
    rows = {row["truck_plate"]: row for row in empty["rows"]}
    assert rows["REP-EMPTY-B"]["readings"] == 0
    assert rows["REP-EMPTY-B"]["in_range_pct"] is None


def test_cold_chain_uses_local_day_boundary(admin_session, create_truck, create_device):
    truck_id = create_truck(plate="REP-TZ")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-TZ")
    _seed_readings(
        device_pk,
        truck_id,
        [
            (_local_datetime(1, 23, 30), -2.0, 80.0),
            (_local_datetime(0, 0, 30), -2.0, 80.0),
        ],
    )
    date_from = (datetime.now(settings.tz).date() - timedelta(days=1)).isoformat()
    date_to = _today()
    response = admin_session.get(
        "/api/v1/reports/cold-chain",
        params={"date_from": date_from, "date_to": date_to, "group_by": "day"},
    ).json()
    assert len(response["rows"]) == 2
    assert {row["bucket"] for row in response["rows"]} == {
        (datetime.now(settings.tz).date() - timedelta(days=1)).isoformat(),
        _today(),
    }


def test_alerts_report_includes_door_and_resolution(
    admin_session, create_truck, create_device
):
    truck_id = create_truck(plate="REP-ALERT")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-ALERT")
    started = datetime.now(UTC) - timedelta(hours=2)
    resolved = datetime.now(UTC) - timedelta(hours=1)
    with SessionLocal() as db:
        db.add(
            Alert(
                truck_id=truck_id,
                device_id=device_pk,
                alert_type="temperatura",
                value=4.0,
                min_value=-5.0,
                max_value=1.0,
                message="Fuera de rango",
                started_at=started,
                resolved_at=resolved,
                status="resuelta",
            )
        )
        db.add(
            Alert(
                truck_id=truck_id,
                device_id=device_pk,
                alert_type="puerta",
                message="Puerta abierta",
                started_at=datetime.now(UTC) - timedelta(minutes=10),
                status="activa",
            )
        )
        db.commit()

    today = _today()
    response = admin_session.get(
        "/api/v1/reports/alerts",
        params={"date_from": today, "date_to": today, "group_by": "type"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["total"] == 2
    assert body["summary"]["resolved"] == 1
    assert body["summary"]["active"] == 1
    assert body["summary"]["door_alerts"] == 1
    assert body["summary"]["by_type"]["puerta"] == 1
    assert body["summary"]["avg_resolution_seconds"] == 3600.0
    assert len(body["rows"]) == 2


def test_trips_report_summary_and_failure_reason(
    admin_session, create_truck, create_driver
):
    truck_id = create_truck(plate="REP-TRIP")
    driver_id, _, _ = create_driver(email="reportes.viajes@test.local")
    started = _local_datetime(0, 8)
    with SessionLocal() as db:
        trip = Trip(
            driver_id=driver_id,
            truck_id=truck_id,
            state="completed",
            started_at=started,
            ended_at=started + timedelta(hours=2),
        )
        db.add(trip)
        db.flush()
        db.add_all(
            [
                TripOrder(
                    trip_id=trip.id,
                    order_index=0,
                    name="Tienda 1",
                    latitude=32.5,
                    longitude=-117.0,
                    state="delivered",
                    started_at=started + timedelta(minutes=10),
                    delivered_at=started + timedelta(minutes=20),
                ),
                TripOrder(
                    trip_id=trip.id,
                    order_index=1,
                    name="Tienda 2",
                    latitude=32.6,
                    longitude=-117.1,
                    state="delivered",
                    started_at=started + timedelta(minutes=30),
                    delivered_at=started + timedelta(minutes=40),
                ),
                TripOrder(
                    trip_id=trip.id,
                    order_index=2,
                    name="Tienda 3",
                    latitude=32.7,
                    longitude=-117.2,
                    state="failed",
                    failure_reason="Cliente cerrado",
                ),
            ]
        )
        db.commit()

    today = _today()
    response = admin_session.get(
        "/api/v1/reports/trips",
        params={"date_from": today, "date_to": today, "group_by": "day"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["trips"] == 1
    assert body["summary"]["delivered_orders"] == 2
    assert body["summary"]["failed_orders"] == 1
    assert body["summary"]["delivery_rate_pct"] == 66.7
    assert body["summary"]["top_failure_reasons"][0]["reason"] == "Cliente cerrado"
    assert body["rows"][0]["top_failure_reason"] == "Cliente cerrado"


def test_ingestion_report_computes_gaps_and_completeness(
    admin_session, create_truck, create_device
):
    truck_id = create_truck(plate="REP-INGEST")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-INGEST")
    first = _local_datetime(0, 8)
    _seed_readings(
        device_pk,
        truck_id,
        [
            (first, -2.0, 80.0),
            (first + timedelta(seconds=120), -2.0, 80.0),
        ],
    )
    with SessionLocal() as db:
        db.add(
            DoorEvent(
                device_id=device_pk,
                truck_id=truck_id,
                is_open=True,
                event_time=first + timedelta(minutes=3),
            )
        )
        db.commit()

    today = _today()
    response = admin_session.get(
        "/api/v1/reports/ingestion",
        params={
            "date_from": today,
            "date_to": today,
            "group_by": "truck",
            "gap_threshold_seconds": 60,
            "sampling_interval_seconds": 60,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["summary"]["readings"] == 2
    assert body["summary"]["gap_count"] == 1
    assert body["summary"]["max_gap_seconds"] == 120
    assert body["summary"]["door_events"] == 1
    assert body["summary"]["door_open_events"] == 1
    assert body["summary"]["completeness_pct"] is not None
    assert body["rows"][0]["gap_count"] == 1

    without_interval = admin_session.get(
        "/api/v1/reports/ingestion",
        params={"date_from": today, "date_to": today},
    ).json()
    assert without_interval["summary"]["completeness_pct"] is None
    assert any(
        warning["code"] == "sampling_interval_missing"
        for warning in without_interval["meta"]["warnings"]
    )


def test_csv_exports(admin_session, create_truck, create_device):
    truck_id = create_truck(plate="REP-CSV")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-CSV")
    today = _today()
    _seed_readings(
        device_pk,
        truck_id,
        [(_local_datetime(0, 8), -2.0, 80.0)],
    )

    response = admin_session.get(
        "/api/v1/reports/cold-chain/export",
        params={"date_from": today, "date_to": today, "group_by": "truck"},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-report-rows"] == "1"
    text = response.content.decode("utf-8")
    assert text.startswith("\ufeff")
    assert "periodo,camion_id,placa" in text
    assert "REP-CSV" in text

    excel = admin_session.get(
        "/api/v1/reports/cold-chain/export",
        params={
            "date_from": today,
            "date_to": today,
            "group_by": "truck",
            "excel": "true",
        },
    )
    assert excel.status_code == 200
    excel_text = excel.content.decode("utf-8")
    assert excel_text.startswith("\ufeffsep=,\r\n")
    assert "periodo,camion_id,placa" in excel_text

    raw = admin_session.get(
        "/api/v1/reports/readings/export",
        params={"date_from": today, "date_to": today},
    )
    assert raw.status_code == 200
    raw_text = raw.content.decode("utf-8")
    assert raw_text.startswith("\ufeff")
    assert "recibido_en,leido_en,camion_id,placa,dispositivo" in raw_text
    assert "ESP32-REP-CSV" in raw_text

    too_wide = admin_session.get(
        "/api/v1/reports/readings/export",
        params={"date_from": "2026-01-01", "date_to": "2026-06-01"},
    )
    assert too_wide.status_code == 422


def test_xlsx_exports(admin_session, create_truck, create_device):
    truck_id = create_truck(plate="REP-XLSX")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-REP-XLSX")
    today = _today()
    _seed_readings(
        device_pk,
        truck_id,
        [(_local_datetime(0, 8), -2.0, 80.0)],
    )

    response = admin_session.get(
        "/api/v1/reports/cold-chain/export",
        params={
            "date_from": today,
            "date_to": today,
            "group_by": "truck",
            "format": "xlsx",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert response.headers["content-disposition"].endswith('.xlsx"')
    assert response.headers["x-report-rows"] == "1"

    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["Resumen", "Datos"]
    summary = workbook["Resumen"]
    data = workbook["Datos"]
    assert summary["A1"].value == "Cadena de frío"
    assert data["A1"].value == "Cadena de frío"
    assert data["A4"].value == "Periodo"
    assert data["B4"].value == "Camión"
    assert data["C4"].value == "Lecturas"
    assert data["B5"].value == "REP-XLSX"
    assert data["C5"].value == 1
    assert data.freeze_panes == "A5"
    assert data.auto_filter.ref
    assert data["A4"].font.bold is True

    raw = admin_session.get(
        "/api/v1/reports/readings/export",
        params={"date_from": today, "date_to": today, "format": "xlsx"},
    )
    assert raw.status_code == 200
    raw_workbook = load_workbook(BytesIO(raw.content))
    assert raw_workbook.sheetnames == ["Datos"]
    raw_data = raw_workbook["Datos"]
    assert raw_data["A1"].value == "Lecturas detalladas"
    assert raw_data["A4"].value == "Recibido"
    assert raw_data["E5"].value == "ESP32-REP-XLSX"

    invalid = admin_session.get(
        "/api/v1/reports/cold-chain/export",
        params={"date_from": today, "date_to": today, "format": "pdf"},
    )
    assert invalid.status_code == 422

    for report in ("alerts", "trips", "ingestion"):
        exported = admin_session.get(
            f"/api/v1/reports/{report}/export",
            params={"date_from": today, "date_to": today, "format": "xlsx"},
        )
        assert exported.status_code == 200
        exported_workbook = load_workbook(BytesIO(exported.content))
        assert exported_workbook.sheetnames == ["Resumen", "Datos"]
