import { api } from "../core/api.js";
import { initProtectedPage } from "../core/app.js";
import { notify } from "../core/notifications.js";
import {
  alertTypeMeta,
  escapeHtml,
  formatDateTime,
  formatHum,
  formatNumber,
  formatPercent,
  formatTemp,
  qs,
  setButtonLoading,
} from "../core/helpers.js";
import {
  emptyRow,
  renderTableState,
  setAriaBusy,
  tableError,
  tableSkeleton,
} from "../components/feedback.js";

const GROUP_LABELS = {
  day: "Día",
  truck: "Camión",
  day_truck: "Día y camión",
  type: "Tipo",
  driver: "Conductor",
};

const bucketFormatter = new Intl.DateTimeFormat("es-MX", {
  day: "2-digit",
  month: "short",
  year: "numeric",
  timeZone: "UTC",
});

const state = {
  catalog: null,
  report: "cold-chain",
  groupBy: "day",
  from: "",
  to: "",
  truckId: "",
  alertType: "",
  data: null,
};

const form = qs("#reportForm");
const reportType = qs("#reportType");
const reportPreset = qs("#reportPreset");
const reportFrom = qs("#reportFrom");
const reportTo = qs("#reportTo");
const reportTruck = qs("#reportTruck");
const reportGroup = qs("#reportGroupBy");
const reportGroupField = qs("#reportGroupField");
const reportAlertType = qs("#reportAlertType");
const reportAlertTypeField = qs("#reportAlertTypeField");
const exportFormat = qs("#exportFormat");
const reportKpis = qs("#reportKpis");
const reportWarnings = qs("#reportWarnings");
const reportStatus = qs("#reportStatus");
const reportNote = qs("#reportNote");
const tableHead = qs("#reportTableHead");
const tableBody = qs("#reportTableBody");
const exportButton = qs("#exportReport");
const exportReadingsButton = qs("#exportReadings");

// --------------------------------------------------------------------------
// Utilidades
// --------------------------------------------------------------------------

function toIsoDate(date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function daysAgoIso(days) {
  const date = new Date();
  date.setDate(date.getDate() - days);
  return toIsoDate(date);
}

function applyPreset(days) {
  reportTo.value = toIsoDate(new Date());
  reportFrom.value = daysAgoIso(Math.max(0, Number(days) - 1));
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const total = Math.max(0, Math.round(Number(seconds)));
  if (total < 60) return `${total} s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes} min ${total % 60} s`;
  const hours = Math.floor(minutes / 60);
  return `${hours} h ${minutes % 60} min`;
}

/**
 * Las fechas de bucket llegan como `YYYY-MM-DD`. Se formatean en UTC para que
 * el navegador no las desplace al día anterior en zonas horarias negativas.
 */
function formatBucket(value) {
  if (!value) return "—";
  const [year, month, day] = value.split("-").map(Number);
  if (!year || !month || !day) return value;
  return bucketFormatter.format(new Date(Date.UTC(year, month - 1, day)));
}

function periodCell(row) {
  return row.bucket ? formatBucket(row.bucket) : "Todo el rango";
}

function truckCell(row) {
  if (!row.truck_id) {
    return state.groupBy === "truck" ? "Sin camión" : "Todos";
  }
  return `<a href="truck-detail.html?id=${row.truck_id}">${escapeHtml(
    row.truck_plate || "Camión"
  )}</a>`;
}

function typeCell(type) {
  const meta = alertTypeMeta(type);
  return `<span class="alert-type-cell"><i class="fa-solid ${meta.icon}" aria-hidden="true"></i> ${escapeHtml(
    meta.label
  )}</span>`;
}

function triggerDownload(url) {
  const link = document.createElement("a");
  link.href = url;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

// --------------------------------------------------------------------------
// Tablas
// --------------------------------------------------------------------------

const TABLE_CONFIG = {
  "cold-chain": {
    columns: 15,
    head: [
      "Periodo",
      "Camión",
      "Lecturas",
      "En rango",
      "Fuera",
      "% en rango",
      "Temp. prom.",
      "Temp. mín.",
      "Temp. máx.",
      "Hum. prom.",
      "Hum. mín.",
      "Hum. máx.",
      "Primera lectura",
      "Última lectura",
      "Alertas",
    ],
    cells: (row) => [
      periodCell(row),
      truckCell(row),
      formatNumber(row.readings),
      formatNumber(row.readings_in_range),
      formatNumber(row.readings_out_of_range),
      formatPercent(row.in_range_pct),
      formatTemp(row.temperature_avg),
      formatTemp(row.temperature_min),
      formatTemp(row.temperature_max),
      formatHum(row.humidity_avg),
      formatHum(row.humidity_min),
      formatHum(row.humidity_max),
      row.first_reading_at ? formatDateTime(row.first_reading_at) : "—",
      row.last_reading_at ? formatDateTime(row.last_reading_at) : "—",
      formatNumber(row.alerts_started),
    ],
  },
  alerts: {
    columns: 10,
    head: [
      "Periodo",
      "Tipo",
      "Camión",
      "Total",
      "Activas",
      "Resueltas",
      "Reconocidas",
      "T. medio",
      "T. máximo",
      "Puerta",
    ],
    cells: (row) => [
      periodCell(row),
      row.alert_type ? typeCell(row.alert_type) : "Todos",
      truckCell(row),
      formatNumber(row.total),
      formatNumber(row.active),
      formatNumber(row.resolved),
      formatNumber(row.acknowledged),
      formatDuration(row.avg_resolution_seconds),
      formatDuration(row.max_resolution_seconds),
      row.alert_type === "puerta" ? "Sí" : "—",
    ],
  },
  trips: {
    columns: 14,
    head: [
      "Periodo",
      "Conductor",
      "Camión",
      "Viajes",
      "Completados",
      "Órdenes",
      "Entregadas",
      "Fallidas",
      "Pendientes",
      "% entrega",
      "Duración media",
      "Entrega media",
      "Motivo de fallo",
      "En curso",
    ],
    cells: (row) => [
      periodCell(row),
      escapeHtml(row.driver_name || "Todos"),
      truckCell(row),
      formatNumber(row.trips),
      formatNumber(row.completed_trips),
      formatNumber(row.orders),
      formatNumber(row.delivered_orders),
      formatNumber(row.failed_orders),
      formatNumber(row.pending_orders),
      formatPercent(row.delivery_rate_pct),
      formatDuration(row.avg_trip_duration_seconds),
      formatDuration(row.avg_order_delivery_seconds),
      escapeHtml(row.top_failure_reason || "—"),
      formatNumber(row.in_progress_trips),
    ],
  },
  ingestion: {
    columns: 11,
    head: [
      "Periodo",
      "Camión",
      "Lecturas",
      "Primera lectura",
      "Última lectura",
      "Huecos",
      "Hueco máximo",
      "Tiempo en hueco",
      "Eventos de puerta",
      "Aperturas",
      "Completitud",
    ],
    cells: (row) => [
      periodCell(row),
      truckCell(row),
      formatNumber(row.readings),
      row.first_reading_at ? formatDateTime(row.first_reading_at) : "—",
      row.last_reading_at ? formatDateTime(row.last_reading_at) : "—",
      formatNumber(row.gap_count),
      formatDuration(row.max_gap_seconds),
      formatDuration(row.gap_seconds_total),
      formatNumber(row.door_events),
      formatNumber(row.door_open_events),
      formatPercent(row.completeness_pct),
    ],
  },
};

function currentConfig() {
  return TABLE_CONFIG[state.report] || TABLE_CONFIG["cold-chain"];
}

function renderTable(rows) {
  const config = currentConfig();
  tableHead.innerHTML = `<tr>${config.head
    .map((label) => `<th scope="col">${escapeHtml(label)}</th>`)
    .join("")}</tr>`;

  if (!rows.length) {
    renderTableState(
      tableBody,
      emptyRow(
        config.columns,
        "fa-chart-line",
        "Sin datos para este rango",
        "Ajusta las fechas, el camión o la agrupación para ver resultados."
      ),
      { onRetry: loadReport }
    );
    return;
  }

  tableBody.innerHTML = rows
    .map(
      (row) =>
        `<tr>${config
          .cells(row)
          .map((cell) => `<td>${cell}</td>`)
          .join("")}</tr>`
    )
    .join("");
}

// --------------------------------------------------------------------------
// Resumen
// --------------------------------------------------------------------------

function kpiCard({ icon = "fa-chart-line", tone = "", label, value, meta }) {
  return `<article class="kpi-card">
    <div class="kpi-card__icon ${tone}"><i class="fa-solid ${icon}" aria-hidden="true"></i></div>
    <div class="kpi-card__content">
      <span class="kpi-card__label">${escapeHtml(label)}</span>
      <div class="kpi-card__value">${escapeHtml(value)}</div>
      <span class="kpi-card__meta">${escapeHtml(meta)}</span>
    </div>
  </article>`;
}

function renderKpis(data) {
  const summary = data.summary;
  let cards = [];

  if (state.report === "cold-chain") {
    cards = [
      kpiCard({
        icon: "fa-temperature-half",
        tone: "kpi-card__icon--temp",
        label: "Lecturas",
        value: formatNumber(summary.readings),
        meta: `${summary.trucks_with_data} camión(es) con datos`,
      }),
      kpiCard({
        icon: "fa-circle-check",
        tone: "kpi-card__icon--success",
        label: "En rango",
        value: formatPercent(summary.in_range_pct),
        meta: `${formatNumber(summary.readings_in_range)} dentro · ${formatNumber(
          summary.readings_out_of_range
        )} fuera`,
      }),
      kpiCard({
        icon: "fa-temperature-low",
        label: "Temperatura promedio",
        value: formatTemp(summary.temperature_avg),
        meta: `Mín. ${formatTemp(summary.temperature_min)} · Máx. ${formatTemp(
          summary.temperature_max
        )}`,
      }),
      kpiCard({
        icon: "fa-droplet",
        label: "Humedad promedio",
        value: formatHum(summary.humidity_avg),
        meta: `Mín. ${formatHum(summary.humidity_min)} · Máx. ${formatHum(
          summary.humidity_max
        )}`,
      }),
      kpiCard({
        icon: "fa-triangle-exclamation",
        label: "Alertas iniciadas",
        value: formatNumber(summary.alerts_started),
        meta: `${summary.trucks_with_overrides} camión(es) con umbrales propios`,
      }),
    ];
  } else if (state.report === "alerts") {
    cards = [
      kpiCard({
        icon: "fa-bell",
        label: "Alertas",
        value: formatNumber(summary.total),
        meta: `${formatNumber(summary.active)} activas`,
      }),
      kpiCard({
        icon: "fa-circle-check",
        tone: "kpi-card__icon--success",
        label: "Resueltas",
        value: formatNumber(summary.resolved),
        meta: `${formatNumber(summary.acknowledged)} reconocidas`,
      }),
      kpiCard({
        icon: "fa-clock",
        label: "Tiempo medio de resolución",
        value: formatDuration(summary.avg_resolution_seconds),
        meta: `P95 ${formatDuration(summary.p95_resolution_seconds)}`,
      }),
      kpiCard({
        icon: "fa-clock-rotate-left",
        label: "Resolución máxima",
        value: formatDuration(summary.max_resolution_seconds),
        meta: "Solo alertas resueltas",
      }),
      kpiCard({
        icon: "fa-truck",
        label: "Alertas de puerta",
        value: formatNumber(summary.door_alerts),
        meta: "Incluidas en el total",
      }),
    ];
  } else if (state.report === "trips") {
    cards = [
      kpiCard({
        icon: "fa-route",
        label: "Viajes",
        value: formatNumber(summary.trips),
        meta: `${formatNumber(summary.completed_trips)} completados`,
      }),
      kpiCard({
        icon: "fa-circle-check",
        tone: "kpi-card__icon--success",
        label: "Entregas",
        value: formatNumber(summary.delivered_orders),
        meta: `${formatNumber(summary.failed_orders)} fallidas`,
      }),
      kpiCard({
        icon: "fa-chart-line",
        label: "Tasa de entrega",
        value: formatPercent(summary.delivery_rate_pct),
        meta: `${formatNumber(summary.orders)} órdenes totales`,
      }),
      kpiCard({
        icon: "fa-clock",
        label: "Duración media",
        value: formatDuration(summary.avg_trip_duration_seconds),
        meta: "Viajes completados",
      }),
      kpiCard({
        icon: "fa-truck-fast",
        label: "Viajes en curso",
        value: formatNumber(summary.in_progress_trips),
        meta: `${formatNumber(summary.pending_orders)} órdenes pendientes`,
      }),
    ];
  } else {
    cards = [
      kpiCard({
        icon: "fa-satellite-dish",
        label: "Lecturas",
        value: formatNumber(summary.readings),
        meta: `${summary.trucks_with_data} camión(es) con datos`,
      }),
      kpiCard({
        icon: "fa-microchip",
        label: "Dispositivos",
        value: formatNumber(summary.devices_reporting),
        meta: "Reportando en el rango",
      }),
      kpiCard({
        icon: "fa-triangle-exclamation",
        label: "Huecos",
        value: formatNumber(summary.gap_count),
        meta: `Máximo ${formatDuration(summary.max_gap_seconds)}`,
      }),
      kpiCard({
        icon: "fa-clock",
        label: "Tiempo en hueco",
        value: formatDuration(summary.gap_seconds_total),
        meta: "Suma de intervalos largos",
      }),
      kpiCard({
        icon: "fa-truck",
        label: "Eventos de puerta",
        value: formatNumber(summary.door_events),
        meta: `${formatNumber(summary.door_open_events)} aperturas`,
      }),
      kpiCard({
        icon: "fa-plug-circle-xmark",
        label: "Desconexiones",
        value: formatNumber(summary.disconnection_alerts),
        meta: `Completitud ${formatPercent(summary.completeness_pct)}`,
      }),
    ];
  }

  reportKpis.innerHTML = cards.join("");
}

// --------------------------------------------------------------------------
// Estado de la pantalla
// --------------------------------------------------------------------------

function renderWarnings(warnings) {
  if (!warnings || !warnings.length) {
    reportWarnings.innerHTML = "";
    reportWarnings.classList.add("hidden");
    return;
  }
  reportWarnings.innerHTML = `<strong>Avisos del reporte</strong><ul>${warnings
    .map((warning) => `<li>${escapeHtml(warning.message)}</li>`)
    .join("")}</ul>`;
  reportWarnings.classList.remove("hidden");
}

function syncControls() {
  const kind = state.catalog?.reports.find((item) => item.key === state.report);
  const options = kind?.group_by_options || [];
  reportGroupField.classList.toggle("hidden", options.length === 0);
  reportGroup.innerHTML = options
    .map(
      (value) =>
        `<option value="${value}">${escapeHtml(GROUP_LABELS[value] || value)}</option>`
    )
    .join("");
  if (options.length && !options.includes(state.groupBy)) {
    state.groupBy = options[0];
  }
  reportGroup.value = state.groupBy;

  reportAlertTypeField.classList.toggle("hidden", state.report !== "alerts");
  if (state.report !== "alerts") {
    reportAlertType.value = "";
  }
}

function readFilters() {
  state.report = reportType.value;
  state.from = reportFrom.value;
  state.to = reportTo.value;
  state.truckId = reportTruck.value;
  state.groupBy = reportGroup.value;
  state.alertType = reportAlertType.value;
}

function buildParams({ forExport = false } = {}) {
  const params = new URLSearchParams({
    date_from: state.from,
    date_to: state.to,
  });
  if (state.truckId) params.set("truck_id", state.truckId);
  if (state.groupBy) params.set("group_by", state.groupBy);
  if (state.report === "alerts" && state.alertType) {
    params.set("alert_type", state.alertType);
  }
  if (forExport) {
    params.set("format", exportFormat.value);
    if (exportFormat.value === "csv") {
      params.set("excel", "true");
    }
  }
  return params;
}

function readingsParams() {
  const params = new URLSearchParams({
    date_from: state.from,
    date_to: state.to,
    format: exportFormat.value,
  });
  if (exportFormat.value === "csv") {
    params.set("excel", "true");
  }
  if (state.truckId) params.set("truck_id", state.truckId);
  return params;
}

async function loadReport() {
  readFilters();
  if (!state.report) return;
  if (!state.from || !state.to) {
    notify.warning("Selecciona una fecha inicial y una final.");
    return;
  }
  if (state.from > state.to) {
    notify.warning("La fecha inicial no puede ser posterior a la fecha final.");
    return;
  }

  const config = currentConfig();
  const submit = form.querySelector("button[type='submit']");
  setButtonLoading(submit, true, "Generando…");
  exportButton.disabled = true;
  exportReadingsButton.disabled = true;
  setAriaBusy(tableBody, true);
  reportStatus.textContent = "Generando reporte…";
  renderTableState(tableBody, tableSkeleton(config.columns, 4, config.columns));

  try {
    const data = await api.get(`/reports/${state.report}?${buildParams()}`);
    state.data = data;
    renderKpis(data);
    renderWarnings(data.meta.warnings);
    renderTable(data.rows);
    const rangeLabel = `${formatBucket(
      data.meta.range.date_from
    )} a ${formatBucket(data.meta.range.date_to)}`;
    reportStatus.textContent = `${data.rows.length} fila(s) · ${rangeLabel}`;
    reportNote.textContent = `Zona horaria ${data.meta.timezone}. ${
      data.meta.truncated
        ? `Vista previa limitada a ${data.meta.row_limit} filas; reduce el rango para ver el resto.`
        : "El resumen y la exportación cubren el rango completo."
    }`;
  } catch (error) {
    renderTableState(tableBody, tableError(config.columns, error.message), {
      onRetry: loadReport,
    });
    reportKpis.innerHTML = "";
    renderWarnings([]);
    reportStatus.textContent = "No se pudo generar el reporte";
    notify.error(error.message, { title: "Error al generar el reporte" });
  } finally {
    setButtonLoading(submit, false);
    exportButton.disabled = false;
    exportReadingsButton.disabled = false;
    setAriaBusy(tableBody, false);
  }
}

// --------------------------------------------------------------------------
// Eventos e inicialización
// --------------------------------------------------------------------------

function populateReports(catalog) {
  reportType.innerHTML = catalog.reports
    .filter((report) => report.preview)
    .map(
      (report) => `<option value="${report.key}">${escapeHtml(report.label)}</option>`
    )
    .join("");
  reportType.value = state.report;
}

function populateTrucks(trucks) {
  reportTruck.innerHTML =
    '<option value="">Todos</option>' +
    trucks
      .map((truck) => `<option value="${truck.id}">${escapeHtml(truck.label)}</option>`)
      .join("");
}

function wireEvents() {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    loadReport();
  });

  reportType.addEventListener("change", () => {
    state.report = reportType.value;
    const kind = state.catalog?.reports.find((item) => item.key === state.report);
    state.groupBy = kind?.default_group_by || "";
    syncControls();
    loadReport();
  });

  reportPreset.addEventListener("change", () => {
    applyPreset(reportPreset.value);
    loadReport();
  });

  exportButton.addEventListener("click", () => {
    readFilters();
    triggerDownload(
      `/api/v1/reports/${state.report}/export?${buildParams({ forExport: true })}`
    );
  });

  exportReadingsButton.addEventListener("click", () => {
    readFilters();
    triggerDownload(`/api/v1/reports/readings/export?${readingsParams()}`);
  });

  qs("#printReport").addEventListener("click", () => window.print());
}

async function init() {
  await initProtectedPage();
  applyPreset(reportPreset.value);
  wireEvents();

  try {
    const [catalog, trucks] = await Promise.all([
      api.get("/reports/catalog"),
      api.get("/trucks/options"),
    ]);
    state.catalog = catalog;
    populateReports(catalog);
    populateTrucks(trucks);
    syncControls();
    await loadReport();
  } catch (error) {
    renderTableState(tableBody, tableError(currentConfig().columns, error.message), {
      onRetry: () => window.location.reload(),
    });
    notify.error(error.message, { title: "No se pudieron cargar los reportes" });
  }
}

init().catch((error) => {
  if (error.message !== "redirecting") {
    console.error(error);
    notify.error("No se pudo inicializar el módulo de reportes.");
  }
});
