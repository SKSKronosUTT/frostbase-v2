"""Índices para los reportes administrativos

Revision ID: 0015_report_indexes
Revises: 0014_ai_conversation_title
Create Date: 2026-11-30

Los reportes agregan por rango de fechas (no siempre por camión) y por tipo de
alerta. Los índices existentes cubren consultas del panel en tiempo real, pero
no estos recorridos analíticos. BRIN es adecuado para ``readings`` porque la
tabla es append-only y las lecturas llegan en orden temporal.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015_report_indexes"
down_revision: str | None = "0014_ai_conversation_title"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_readings_timestamp_brin",
        "readings",
        ["reading_timestamp"],
        postgresql_using="brin",
    )
    op.create_index("ix_alerts_started_at", "alerts", ["started_at"])
    op.create_index(
        "ix_alerts_type_started",
        "alerts",
        ["alert_type", "started_at"],
    )
    op.create_index("ix_trips_started_at", "trips", ["started_at"])
    op.create_index(
        "ix_door_events_truck_time",
        "door_events",
        ["truck_id", "event_time"],
    )


def downgrade() -> None:
    op.drop_index("ix_door_events_truck_time", table_name="door_events")
    op.drop_index("ix_trips_started_at", table_name="trips")
    op.drop_index("ix_alerts_type_started", table_name="alerts")
    op.drop_index("ix_alerts_started_at", table_name="alerts")
    op.drop_index("ix_readings_timestamp_brin", table_name="readings")
