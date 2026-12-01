"""Consultas SQL de los reportes.

Las consultas devuelven el grano más fino de cada reporte; el servicio hace
el rollup al ``group_by`` solicitado. Se usa SQL explícito porque intervienen
funciones de PostgreSQL difíciles de expresar con comodidad en Core
(``date_trunc`` con zona horaria, ``FILTER``, ``percentile_cont``, ``lag``).

Todos los valores variables se envían como ``bindparam`` tipados: el texto de
las consultas es estático y no se interpola ningún filtro.
"""

from collections.abc import Iterator
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, Integer, Text, bindparam, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

BindValue = tuple[Any, Any]


def _stmt(sql: str, **params: BindValue):
    binds = [
        bindparam(name, value, type_=type_) for name, (value, type_) in params.items()
    ]
    return text(sql).bindparams(*binds)


# --------------------------------------------------------------------------
# Cadena de frío
# --------------------------------------------------------------------------

_COLD_CHAIN_CTE = """
WITH base AS (
    SELECT
        (date_trunc('day', timezone(:tz, r.reading_timestamp)))::date AS bucket,
        r.truck_id,
        r.temperature,
        r.humidity,
        r.reading_timestamp,
        (
            (o.temperature_ideal IS NOT NULL AND o.temperature_tolerance IS NOT NULL)
            OR (o.humidity_ideal IS NOT NULL AND o.humidity_tolerance IS NOT NULL)
        ) AS has_override,
        CASE
            WHEN o.temperature_ideal IS NOT NULL AND o.temperature_tolerance IS NOT NULL
                THEN o.temperature_ideal - o.temperature_tolerance
            ELSE :global_temp_min
        END AS temp_min,
        CASE
            WHEN o.temperature_ideal IS NOT NULL AND o.temperature_tolerance IS NOT NULL
                THEN o.temperature_ideal + o.temperature_tolerance
            ELSE :global_temp_max
        END AS temp_max,
        CASE
            WHEN o.humidity_ideal IS NOT NULL AND o.humidity_tolerance IS NOT NULL
                THEN o.humidity_ideal - o.humidity_tolerance
            ELSE :global_hum_min
        END AS hum_min,
        CASE
            WHEN o.humidity_ideal IS NOT NULL AND o.humidity_tolerance IS NOT NULL
                THEN o.humidity_ideal + o.humidity_tolerance
            ELSE :global_hum_max
        END AS hum_max
    FROM readings r
    LEFT JOIN truck_threshold_overrides o ON o.truck_id = r.truck_id
    WHERE r.truck_id IS NOT NULL
      AND r.reading_timestamp >= :start_utc
      AND r.reading_timestamp < :end_utc
      AND (:truck_id IS NULL OR r.truck_id = :truck_id)
),
flagged AS (
    SELECT
        base.*,
        (
            temperature BETWEEN temp_min AND temp_max
            AND humidity BETWEEN hum_min AND hum_max
        ) AS is_valid
    FROM base
)
"""

COLD_CHAIN_ROWS_SQL = (
    _COLD_CHAIN_CTE
    + """
SELECT
    bucket,
    truck_id,
    t.plate AS truck_plate,
    count(*)::int AS readings,
    (count(*) FILTER (WHERE is_valid))::int AS readings_in_range,
    (count(*) FILTER (WHERE NOT is_valid))::int AS readings_out_of_range,
    (
        count(*) FILTER (WHERE is_valid)::numeric * 100.0
        / nullif(count(*), 0)
    ) AS in_range_pct,
    avg(temperature) AS temperature_avg,
    min(temperature) AS temperature_min,
    max(temperature) AS temperature_max,
    avg(humidity) AS humidity_avg,
    min(humidity) AS humidity_min,
    max(humidity) AS humidity_max,
    min(reading_timestamp) AS first_reading_at,
    max(reading_timestamp) AS last_reading_at,
    bool_or(has_override) AS has_override
FROM flagged
JOIN trucks t ON t.id = flagged.truck_id
GROUP BY bucket, truck_id, t.plate
ORDER BY bucket, t.plate
"""
)

COLD_CHAIN_SUMMARY_SQL = (
    _COLD_CHAIN_CTE
    + """
SELECT
    count(DISTINCT truck_id)::int AS trucks_with_data,
    (count(DISTINCT truck_id) FILTER (WHERE has_override))::int
        AS trucks_with_overrides,
    count(*)::int AS readings,
    (count(*) FILTER (WHERE is_valid))::int AS readings_in_range,
    (count(*) FILTER (WHERE NOT is_valid))::int AS readings_out_of_range,
    (
        count(*) FILTER (WHERE is_valid)::numeric * 100.0
        / nullif(count(*), 0)
    ) AS in_range_pct,
    avg(temperature) AS temperature_avg,
    min(temperature) AS temperature_min,
    max(temperature) AS temperature_max,
    avg(humidity) AS humidity_avg,
    min(humidity) AS humidity_min,
    max(humidity) AS humidity_max
FROM flagged
"""
)

COLD_CHAIN_ALERTS_SQL = """
SELECT
    (date_trunc('day', timezone(:tz, a.started_at)))::date AS bucket,
    a.truck_id,
    count(*)::int AS alerts_started
FROM alerts a
WHERE a.alert_type IN ('temperatura', 'humedad')
  AND a.truck_id IS NOT NULL
  AND a.started_at >= :start_utc
  AND a.started_at < :end_utc
  AND (:truck_id IS NULL OR a.truck_id = :truck_id)
GROUP BY 1, 2
ORDER BY 1, 2
"""


def cold_chain_rows(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    global_temp_min: float,
    global_temp_max: float,
    global_hum_min: float,
    global_hum_max: float,
) -> list[RowMapping]:
    stmt = _stmt(
        COLD_CHAIN_ROWS_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        global_temp_min=(global_temp_min, Float),
        global_temp_max=(global_temp_max, Float),
        global_hum_min=(global_hum_min, Float),
        global_hum_max=(global_hum_max, Float),
    )
    return list(db.execute(stmt).mappings())


def cold_chain_summary(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    global_temp_min: float,
    global_temp_max: float,
    global_hum_min: float,
    global_hum_max: float,
) -> RowMapping:
    stmt = _stmt(
        COLD_CHAIN_SUMMARY_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        global_temp_min=(global_temp_min, Float),
        global_temp_max=(global_temp_max, Float),
        global_hum_min=(global_hum_min, Float),
        global_hum_max=(global_hum_max, Float),
    )
    return db.execute(stmt).mappings().one()


def cold_chain_alerts(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
) -> list[RowMapping]:
    stmt = _stmt(
        COLD_CHAIN_ALERTS_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
    )
    return list(db.execute(stmt).mappings())


# --------------------------------------------------------------------------
# Alertas
# --------------------------------------------------------------------------

_ALERTS_BASE_CTE = """
WITH base AS (
    SELECT
        (date_trunc('day', timezone(:tz, a.started_at)))::date AS bucket,
        a.alert_type,
        a.truck_id,
        a.status,
        a.acknowledged_at,
        a.started_at,
        a.resolved_at,
        CASE
            WHEN a.resolved_at IS NOT NULL
                THEN GREATEST(EXTRACT(EPOCH FROM (a.resolved_at - a.started_at)), 0)
            ELSE NULL
        END AS resolution_seconds
    FROM alerts a
    WHERE a.started_at >= :start_utc
      AND a.started_at < :end_utc
      AND (:truck_id IS NULL OR a.truck_id = :truck_id)
      AND (:alert_type IS NULL OR a.alert_type = :alert_type)
)
"""

ALERTS_ROWS_SQL = (
    _ALERTS_BASE_CTE
    + """
SELECT
    g.bucket,
    g.alert_type,
    g.truck_id,
    t.plate AS truck_plate,
    count(*)::int AS total,
    (count(*) FILTER (WHERE g.status = 'activa'))::int AS active,
    (count(*) FILTER (WHERE g.status = 'resuelta'))::int AS resolved,
    (count(*) FILTER (WHERE g.acknowledged_at IS NOT NULL))::int AS acknowledged,
    avg(g.resolution_seconds)
        FILTER (WHERE g.status = 'resuelta') AS avg_resolution_seconds,
    (max(g.resolution_seconds)
        FILTER (WHERE g.status = 'resuelta'))::int AS max_resolution_seconds
FROM base g
LEFT JOIN trucks t ON t.id = g.truck_id
GROUP BY g.bucket, g.alert_type, g.truck_id, t.plate
ORDER BY g.bucket, g.alert_type, t.plate NULLS LAST
"""
)

ALERTS_SUMMARY_SQL = (
    _ALERTS_BASE_CTE
    + """
SELECT
    count(*)::int AS total,
    (count(*) FILTER (WHERE status = 'activa'))::int AS active,
    (count(*) FILTER (WHERE status = 'resuelta'))::int AS resolved,
    (count(*) FILTER (WHERE acknowledged_at IS NOT NULL))::int AS acknowledged,
    (count(*) FILTER (WHERE alert_type = 'puerta'))::int AS door_alerts,
    avg(resolution_seconds)
        FILTER (WHERE status = 'resuelta') AS avg_resolution_seconds,
    percentile_cont(0.95)
        WITHIN GROUP (ORDER BY resolution_seconds::double precision)
        FILTER (WHERE status = 'resuelta') AS p95_resolution_seconds,
    (max(resolution_seconds)
        FILTER (WHERE status = 'resuelta'))::int AS max_resolution_seconds,
    COALESCE(
        (
            SELECT jsonb_object_agg(x.alert_type, x.total)
            FROM (
                SELECT alert_type, count(*)::int AS total
                FROM base
                GROUP BY alert_type
            ) x
        ),
        '{}'::jsonb
    ) AS by_type
FROM base
"""
)


def alerts_rows(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    alert_type: str | None,
) -> list[RowMapping]:
    stmt = _stmt(
        ALERTS_ROWS_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        alert_type=(alert_type, Text),
    )
    return list(db.execute(stmt).mappings())


def alerts_summary(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    alert_type: str | None,
) -> RowMapping:
    stmt = _stmt(
        ALERTS_SUMMARY_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        alert_type=(alert_type, Text),
    )
    return db.execute(stmt).mappings().one()


# --------------------------------------------------------------------------
# Viajes y entregas
# --------------------------------------------------------------------------

TRIPS_ROWS_SQL = """
WITH trips_base AS (
    SELECT
        t.id,
        t.driver_id,
        t.truck_id,
        t.started_at,
        t.ended_at,
        t.state,
        (date_trunc('day', timezone(:tz, t.started_at)))::date AS bucket
    FROM trips t
    WHERE t.started_at >= :start_utc
      AND t.started_at < :end_utc
      AND (:truck_id IS NULL OR t.truck_id = :truck_id)
      AND (:driver_id IS NULL OR t.driver_id = :driver_id)
),
trip_agg AS (
    SELECT
        bucket,
        driver_id,
        truck_id,
        count(*)::int AS trips,
        (count(*) FILTER (WHERE state = 'completed'))::int AS completed_trips,
        (count(*) FILTER (WHERE state = 'in_progress'))::int AS in_progress_trips,
        avg(EXTRACT(EPOCH FROM (ended_at - started_at)))
            FILTER (WHERE state = 'completed') AS avg_trip_duration_seconds
    FROM trips_base
    GROUP BY bucket, driver_id, truck_id
),
order_agg AS (
    SELECT
        tb.bucket,
        tb.driver_id,
        tb.truck_id,
        count(o.id)::int AS orders,
        (count(*) FILTER (WHERE o.state = 'delivered'))::int AS delivered_orders,
        (count(*) FILTER (WHERE o.state = 'failed'))::int AS failed_orders,
        (count(*) FILTER (WHERE o.state IN ('pending', 'in_delivery')))::int
            AS pending_orders,
        avg(EXTRACT(EPOCH FROM (o.delivered_at - o.started_at)))
            FILTER (
                WHERE o.state = 'delivered'
                  AND o.started_at IS NOT NULL
                  AND o.delivered_at IS NOT NULL
            ) AS avg_order_delivery_seconds
    FROM trips_base tb
    LEFT JOIN trip_orders o ON o.trip_id = tb.id
    GROUP BY tb.bucket, tb.driver_id, tb.truck_id
)
SELECT
    ta.bucket,
    ta.driver_id,
    btrim(concat_ws(' ', d.first_name, d.middle_name, d.last_name)) AS driver_name,
    ta.truck_id,
    tr.plate AS truck_plate,
    ta.trips,
    ta.completed_trips,
    ta.in_progress_trips,
    COALESCE(oa.orders, 0) AS orders,
    COALESCE(oa.delivered_orders, 0) AS delivered_orders,
    COALESCE(oa.failed_orders, 0) AS failed_orders,
    COALESCE(oa.pending_orders, 0) AS pending_orders,
    (
        COALESCE(oa.delivered_orders, 0)::numeric * 100.0
        / nullif(COALESCE(oa.orders, 0), 0)
    ) AS delivery_rate_pct,
    ta.avg_trip_duration_seconds,
    oa.avg_order_delivery_seconds
FROM trip_agg ta
JOIN drivers d ON d.id = ta.driver_id
JOIN trucks tr ON tr.id = ta.truck_id
LEFT JOIN order_agg oa
    ON oa.bucket = ta.bucket
   AND oa.driver_id = ta.driver_id
   AND oa.truck_id = ta.truck_id
ORDER BY ta.bucket, tr.plate
"""

TRIPS_SUMMARY_SQL = """
WITH trips_base AS (
    SELECT
        t.id,
        t.started_at,
        t.ended_at,
        t.state
    FROM trips t
    WHERE t.started_at >= :start_utc
      AND t.started_at < :end_utc
      AND (:truck_id IS NULL OR t.truck_id = :truck_id)
      AND (:driver_id IS NULL OR t.driver_id = :driver_id)
),
trip_summary AS (
    SELECT
        count(*)::int AS trips,
        (count(*) FILTER (WHERE state = 'completed'))::int AS completed_trips,
        (count(*) FILTER (WHERE state = 'in_progress'))::int AS in_progress_trips,
        avg(EXTRACT(EPOCH FROM (ended_at - started_at)))
            FILTER (WHERE state = 'completed') AS avg_trip_duration_seconds
    FROM trips_base
),
order_summary AS (
    SELECT
        count(o.id)::int AS orders,
        (count(*) FILTER (WHERE o.state = 'delivered'))::int AS delivered_orders,
        (count(*) FILTER (WHERE o.state = 'failed'))::int AS failed_orders,
        (count(*) FILTER (WHERE o.state IN ('pending', 'in_delivery')))::int
            AS pending_orders,
        avg(EXTRACT(EPOCH FROM (o.delivered_at - o.started_at)))
            FILTER (
                WHERE o.state = 'delivered'
                  AND o.started_at IS NOT NULL
                  AND o.delivered_at IS NOT NULL
            ) AS avg_order_delivery_seconds
    FROM trips_base tb
    LEFT JOIN trip_orders o ON o.trip_id = tb.id
)
SELECT
    ts.trips,
    ts.completed_trips,
    ts.in_progress_trips,
    os.orders,
    os.delivered_orders,
    os.failed_orders,
    os.pending_orders,
    (
        os.delivered_orders::numeric * 100.0
        / nullif(os.orders, 0)
    ) AS delivery_rate_pct,
    ts.avg_trip_duration_seconds,
    os.avg_order_delivery_seconds
FROM trip_summary ts
CROSS JOIN order_summary os
"""

TRIPS_FAILURES_SQL = """
SELECT
    o.failure_reason AS reason,
    count(*)::int AS failure_count
FROM trip_orders o
JOIN trips t ON t.id = o.trip_id
WHERE o.state = 'failed'
  AND t.started_at >= :start_utc
  AND t.started_at < :end_utc
  AND (:truck_id IS NULL OR t.truck_id = :truck_id)
  AND (:driver_id IS NULL OR t.driver_id = :driver_id)
GROUP BY o.failure_reason
ORDER BY failure_count DESC, reason ASC
LIMIT 5
"""

TRIPS_FAILURES_BY_GRAIN_SQL = """
SELECT
    (date_trunc('day', timezone(:tz, t.started_at)))::date AS bucket,
    t.driver_id,
    t.truck_id,
    o.failure_reason AS reason,
    count(*)::int AS failure_count
FROM trip_orders o
JOIN trips t ON t.id = o.trip_id
WHERE o.state = 'failed'
  AND t.started_at >= :start_utc
  AND t.started_at < :end_utc
  AND (:truck_id IS NULL OR t.truck_id = :truck_id)
  AND (:driver_id IS NULL OR t.driver_id = :driver_id)
GROUP BY 1, 2, 3, 4
ORDER BY 1, 2, 3, failure_count DESC, reason ASC
"""


def trips_rows(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    driver_id: int | None,
) -> list[RowMapping]:
    stmt = _stmt(
        TRIPS_ROWS_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        driver_id=(driver_id, Integer),
    )
    return list(db.execute(stmt).mappings())


def trips_summary(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    driver_id: int | None,
) -> RowMapping:
    stmt = _stmt(
        TRIPS_SUMMARY_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        driver_id=(driver_id, Integer),
    )
    return db.execute(stmt).mappings().one()


def trips_failures(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    driver_id: int | None,
) -> list[RowMapping]:
    stmt = _stmt(
        TRIPS_FAILURES_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        driver_id=(driver_id, Integer),
    )
    return list(db.execute(stmt).mappings())


def trips_failures_by_grain(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    driver_id: int | None,
) -> list[RowMapping]:
    stmt = _stmt(
        TRIPS_FAILURES_BY_GRAIN_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        driver_id=(driver_id, Integer),
    )
    return list(db.execute(stmt).mappings())


# --------------------------------------------------------------------------
# Ingesta y conectividad
# --------------------------------------------------------------------------

_INGESTION_READINGS_CTE = """
WITH readings_base AS (
    SELECT
        r.id,
        r.device_id,
        r.truck_id,
        r.reading_timestamp,
        (date_trunc('day', timezone(:tz, r.reading_timestamp)))::date AS bucket,
        lag(r.reading_timestamp) OVER (
            PARTITION BY r.device_id
            ORDER BY r.reading_timestamp, r.id
        ) AS prev_reading_at
    FROM readings r
    WHERE r.truck_id IS NOT NULL
      AND r.reading_timestamp >= :start_utc
      AND r.reading_timestamp < :end_utc
      AND (:truck_id IS NULL OR r.truck_id = :truck_id)
      AND (:device_id IS NULL OR r.device_id = :device_id)
),
gaps AS (
    SELECT
        (date_trunc('day', timezone(:tz, prev_reading_at)))::date AS bucket,
        truck_id,
        floor(EXTRACT(EPOCH FROM (reading_timestamp - prev_reading_at)))::bigint
            AS gap_seconds
    FROM readings_base
    WHERE prev_reading_at IS NOT NULL
      AND EXTRACT(EPOCH FROM (reading_timestamp - prev_reading_at))
          > :gap_threshold_seconds
)
"""

INGESTION_ROWS_SQL = (
    _INGESTION_READINGS_CTE
    + """
, reading_agg AS (
    SELECT
        bucket,
        truck_id,
        count(*)::int AS readings,
        min(reading_timestamp) AS first_reading_at,
        max(reading_timestamp) AS last_reading_at
    FROM readings_base
    GROUP BY bucket, truck_id
),
gap_agg AS (
    SELECT
        bucket,
        truck_id,
        count(*)::int AS gap_count,
        (max(gap_seconds))::int AS max_gap_seconds,
        (sum(gap_seconds))::bigint AS gap_seconds_total
    FROM gaps
    GROUP BY bucket, truck_id
),
door_agg AS (
    SELECT
        (date_trunc('day', timezone(:tz, d.event_time)))::date AS bucket,
        d.truck_id,
        count(*)::int AS door_events,
        (count(*) FILTER (WHERE d.is_open))::int AS door_open_events
    FROM door_events d
    WHERE d.event_time >= :start_utc
      AND d.event_time < :end_utc
      AND (:truck_id IS NULL OR d.truck_id = :truck_id)
    GROUP BY 1, 2
),
covered AS (
    SELECT
        ra.*,
        floor(EXTRACT(EPOCH FROM (
            least(:end_utc, ((ra.bucket + 1)::timestamp AT TIME ZONE :tz))
            - greatest(:start_utc, (ra.bucket::timestamp AT TIME ZONE :tz))
        )))::bigint AS window_seconds
    FROM reading_agg ra
)
SELECT
    c.bucket,
    c.truck_id,
    t.plate AS truck_plate,
    c.readings,
    c.first_reading_at,
    c.last_reading_at,
    COALESCE(g.gap_count, 0) AS gap_count,
    g.max_gap_seconds,
    COALESCE(g.gap_seconds_total, 0) AS gap_seconds_total,
    COALESCE(d.door_events, 0) AS door_events,
    COALESCE(d.door_open_events, 0) AS door_open_events,
    c.window_seconds
FROM covered c
LEFT JOIN gap_agg g
    ON g.bucket = c.bucket AND g.truck_id = c.truck_id
LEFT JOIN door_agg d
    ON d.bucket = c.bucket AND d.truck_id = c.truck_id
JOIN trucks t ON t.id = c.truck_id
ORDER BY c.bucket, t.plate
"""
)

INGESTION_SUMMARY_SQL = (
    _INGESTION_READINGS_CTE
    + """
SELECT
    count(DISTINCT truck_id)::int AS trucks_with_data,
    count(DISTINCT device_id)::int AS devices_reporting,
    count(*)::int AS readings,
    min(reading_timestamp) AS first_reading_at,
    max(reading_timestamp) AS last_reading_at,
    (SELECT count(*)::int FROM gaps) AS gap_count,
    (SELECT (max(gap_seconds))::int FROM gaps) AS max_gap_seconds,
    COALESCE((SELECT sum(gap_seconds)::bigint FROM gaps), 0)
        AS gap_seconds_total,
    CASE
        WHEN :sampling_interval_seconds IS NULL THEN NULL
        ELSE least(
            100.0,
            count(*)::numeric * :sampling_interval_seconds * 100.0
            / nullif(EXTRACT(EPOCH FROM (:end_utc - :start_utc)), 0)
        )
    END AS completeness_pct
FROM readings_base
"""
)

INGESTION_DOOR_SQL = """
SELECT
    count(*)::int AS door_events,
    (count(*) FILTER (WHERE is_open))::int AS door_open_events
FROM door_events
WHERE event_time >= :start_utc
  AND event_time < :end_utc
  AND (:truck_id IS NULL OR truck_id = :truck_id)
"""

INGESTION_DISCONNECTION_SQL = """
SELECT count(*)::int AS disconnection_alerts
FROM alerts
WHERE alert_type = 'desconexion'
  AND started_at >= :start_utc
  AND started_at < :end_utc
  AND (:truck_id IS NULL OR truck_id = :truck_id)
"""


def ingestion_rows(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    device_id: int | None,
    gap_threshold_seconds: int,
) -> list[RowMapping]:
    stmt = _stmt(
        INGESTION_ROWS_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        device_id=(device_id, Integer),
        gap_threshold_seconds=(gap_threshold_seconds, Integer),
    )
    return list(db.execute(stmt).mappings())


def ingestion_summary(
    db: Session,
    *,
    tz: str,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    device_id: int | None,
    gap_threshold_seconds: int,
    sampling_interval_seconds: int | None,
) -> RowMapping:
    stmt = _stmt(
        INGESTION_SUMMARY_SQL,
        tz=(tz, Text),
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        device_id=(device_id, Integer),
        gap_threshold_seconds=(gap_threshold_seconds, Integer),
        sampling_interval_seconds=(sampling_interval_seconds, Integer),
    )
    return db.execute(stmt).mappings().one()


def ingestion_door_summary(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
) -> RowMapping:
    stmt = _stmt(
        INGESTION_DOOR_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
    )
    return db.execute(stmt).mappings().one()


def ingestion_disconnection_alerts(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
) -> int:
    stmt = _stmt(
        INGESTION_DISCONNECTION_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
    )
    return int(db.execute(stmt).scalar_one())


# --------------------------------------------------------------------------
# Lecturas crudas
# --------------------------------------------------------------------------

READINGS_COUNT_SQL = """
SELECT count(*)::int
FROM readings r
WHERE r.reading_timestamp >= :start_utc
  AND r.reading_timestamp < :end_utc
  AND (:truck_id IS NULL OR r.truck_id = :truck_id)
  AND (:device_id IS NULL OR r.device_id = :device_id)
"""

READINGS_ROWS_SQL = """
WITH base AS (
    SELECT
        r.id,
        r.received_at,
        r.reading_timestamp,
        r.truck_id,
        t.plate AS truck_plate,
        d.device_id AS device_identifier,
        r.temperature,
        r.humidity,
        r.latitude,
        r.longitude,
        CASE
            WHEN o.temperature_ideal IS NOT NULL AND o.temperature_tolerance IS NOT NULL
                THEN o.temperature_ideal - o.temperature_tolerance
            ELSE :global_temp_min
        END AS temp_min,
        CASE
            WHEN o.temperature_ideal IS NOT NULL AND o.temperature_tolerance IS NOT NULL
                THEN o.temperature_ideal + o.temperature_tolerance
            ELSE :global_temp_max
        END AS temp_max,
        CASE
            WHEN o.humidity_ideal IS NOT NULL AND o.humidity_tolerance IS NOT NULL
                THEN o.humidity_ideal - o.humidity_tolerance
            ELSE :global_hum_min
        END AS hum_min,
        CASE
            WHEN o.humidity_ideal IS NOT NULL AND o.humidity_tolerance IS NOT NULL
                THEN o.humidity_ideal + o.humidity_tolerance
            ELSE :global_hum_max
        END AS hum_max
    FROM readings r
    LEFT JOIN trucks t ON t.id = r.truck_id
    JOIN devices d ON d.id = r.device_id
    LEFT JOIN truck_threshold_overrides o ON o.truck_id = r.truck_id
    WHERE r.reading_timestamp >= :start_utc
      AND r.reading_timestamp < :end_utc
      AND (:truck_id IS NULL OR r.truck_id = :truck_id)
      AND (:device_id IS NULL OR r.device_id = :device_id)
)
SELECT
    received_at,
    reading_timestamp,
    truck_id,
    truck_plate,
    device_identifier,
    temperature,
    humidity,
    latitude,
    longitude,
    CASE
        WHEN temperature BETWEEN temp_min AND temp_max
         AND humidity BETWEEN hum_min AND hum_max
            THEN 'si'
        ELSE 'no'
    END AS en_rango
FROM base
ORDER BY reading_timestamp DESC, id DESC
"""


def readings_count(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    device_id: int | None,
) -> int:
    stmt = _stmt(
        READINGS_COUNT_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        device_id=(device_id, Integer),
    )
    return int(db.execute(stmt).scalar_one())


def readings_stream(
    db: Session,
    *,
    start_utc: datetime,
    end_utc: datetime,
    truck_id: int | None,
    device_id: int | None,
    global_temp_min: float,
    global_temp_max: float,
    global_hum_min: float,
    global_hum_max: float,
) -> Iterator[RowMapping]:
    stmt = _stmt(
        READINGS_ROWS_SQL,
        start_utc=(start_utc, DateTime(timezone=True)),
        end_utc=(end_utc, DateTime(timezone=True)),
        truck_id=(truck_id, Integer),
        device_id=(device_id, Integer),
        global_temp_min=(global_temp_min, Float),
        global_temp_max=(global_temp_max, Float),
        global_hum_min=(global_hum_min, Float),
        global_hum_max=(global_hum_max, Float),
    )
    result = db.execute(stmt.execution_options(stream_results=True))
    yield from result.mappings()


# --------------------------------------------------------------------------
# Catálogo auxiliar
# --------------------------------------------------------------------------

ACTIVE_TRUCKS_SQL = """
SELECT id, plate
FROM trucks
WHERE is_deleted = false
  AND (:truck_id IS NULL OR id = :truck_id)
ORDER BY plate
"""


def active_trucks(db: Session, *, truck_id: int | None) -> list[RowMapping]:
    stmt = _stmt(ACTIVE_TRUCKS_SQL, truck_id=(truck_id, Integer))
    return list(db.execute(stmt).mappings())
