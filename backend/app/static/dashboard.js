const filterForm = document.getElementById("date-filter");
const startDateInput = document.getElementById("start-date");
const endDateInput = document.getElementById("end-date");
const resetButton = document.getElementById("reset-dates");
const statusBanner = document.getElementById("dashboard-status");
const emptyState = document.getElementById("empty-state");
const dashboardContent = document.getElementById("dashboard-content");
const applyButton = filterForm.querySelector('button[type="submit"]');
const sessionUsername = document.getElementById("session-username");
const signOutButton = document.getElementById("sign-out-button");
const exportButton = document.getElementById("export-report");
const monthlyVolumeChart = document.getElementById("monthly-volume-chart");
const monthlyVolumeStatus = document.getElementById("monthly-volume-status");
const liveRefreshStatus = document.getElementById("live-refresh-status");
const dashboardAuthEnabled =
  document.querySelector('meta[name="dashboard-auth-enabled"]')?.content !== "false";
let analyticsRequestId = 0;
let currentAnalyticsData = null;

function setStatus(message, state = "") {
  statusBanner.textContent = message;
  statusBanner.className = `status-banner${state ? ` is-${state}` : ""}`;
}

function setRefreshStatus(message, state = "") {
  liveRefreshStatus.className = `live-refresh-label${state ? ` is-${state}` : ""}`;
  const indicator = document.createElement("i");
  indicator.setAttribute("aria-hidden", "true");
  liveRefreshStatus.replaceChildren(indicator, document.createTextNode(message));
}

function clearList(element) {
  element.replaceChildren();
}

function appendEmptyMessage(element, message = "No data") {
  const item = document.createElement("li");
  item.className = "list-empty";
  item.textContent = message;
  element.append(item);
}

function formatCurrency(currency, value) {
  const amount = Number(value);
  if (!Number.isFinite(amount)) {
    return `${currency} ${String(value)}`;
  }

  try {
    return new Intl.NumberFormat(undefined, {
      style: "currency",
      currency,
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    }).format(amount);
  } catch {
    return `${currency} ${amount.toFixed(2)}`;
  }
}

function formatCount(value) {
  return new Intl.NumberFormat().format(Number(value) || 0);
}

function renderCurrencyList(element, amounts) {
  clearList(element);
  const rows = Object.entries(amounts ?? {}).sort(([left], [right]) =>
    left.localeCompare(right),
  );
  if (rows.length === 0) {
    appendEmptyMessage(element);
    return;
  }

  for (const [currency, amount] of rows) {
    const item = document.createElement("li");
    const name = document.createElement("span");
    const value = document.createElement("strong");
    name.textContent = currency;
    value.textContent = formatCurrency(currency, amount);
    item.append(name, value);
    element.append(item);
  }
}

function statusDotClass(status) {
  return `status-dot-${status.toLowerCase().replaceAll("_", "-")}`;
}

function renderStatusChart(element, statuses, label) {
  element.replaceChildren();
  const rows = Object.entries(statuses ?? []).map(([status, value]) => [
    status,
    Number(value) || 0,
  ]);
  const total = rows.reduce((sum, [, count]) => sum + count, 0);
  if (total <= 0) {
    element.classList.add("is-empty");
    element.setAttribute("aria-label", `${label}: no status activity`);
    return;
  }

  element.classList.remove("is-empty");
  element.setAttribute(
    "aria-label",
    `${label}: ${rows.filter(([, count]) => count > 0).map(([status, count]) => `${status.replaceAll("_", " ")} ${formatCount(count)}`).join(", ")}`,
  );
  for (const [status, count] of rows) {
    if (count <= 0) continue;
    const segment = document.createElement("span");
    segment.className = `status-chart-segment ${statusDotClass(status)}`;
    segment.style.flexBasis = `${(count / total) * 100}%`;
    segment.setAttribute("aria-hidden", "true");
    element.append(segment);
  }
}

function renderStatusList(element, statuses) {
  clearList(element);
  const rows = Object.entries(statuses ?? {});
  if (rows.length === 0) {
    appendEmptyMessage(element);
    return;
  }

  for (const [status, count] of rows) {
    const item = document.createElement("li");
    const name = document.createElement("span");
    const dot = document.createElement("span");
    const value = document.createElement("strong");
    name.className = "status-name";
    dot.className = `status-dot ${statusDotClass(status)}`;
    dot.setAttribute("aria-hidden", "true");
    name.append(dot, document.createTextNode(status.replaceAll("_", " ")));
    value.textContent = formatCount(count);
    item.append(name, value);
    element.append(item);
  }
}

function renderLedger(ledger) {
  const container = document.getElementById("ledger-totals");
  container.replaceChildren();
  const rows = Object.entries(ledger ?? {}).sort(([left], [right]) =>
    left.localeCompare(right),
  );
  if (rows.length === 0) {
    const message = document.createElement("p");
    message.className = "list-empty";
    message.textContent = "No ledger entries";
    container.append(message);
    return;
  }

  for (const [currency, totals] of rows) {
    const section = document.createElement("section");
    const title = document.createElement("h3");
    const values = document.createElement("div");
    title.textContent = currency;
    values.className = "ledger-values";
    for (const [label, field] of [
      ["Debits", "debit_total"],
      ["Credits", "credit_total"],
    ]) {
      const item = document.createElement("div");
      const name = document.createElement("span");
      const amount = document.createElement("strong");
      name.textContent = label;
      amount.textContent = formatCurrency(currency, totals[field]);
      item.append(name, amount);
      values.append(item);
    }
    section.className = "ledger-currency";
    section.append(title, values);
    container.append(section);
  }
}

function hasAnalytics(data) {
  return (
    data.payments.total_count > 0 ||
    data.refunds.total_count > 0 ||
    data.settlements.total_count > 0 ||
    data.reconciliation.matched_runs > 0 ||
    data.reconciliation.mismatched_runs > 0 ||
    data.reconciliation.open_exceptions > 0 ||
    Object.keys(data.ledger).length > 0
  );
}

function renderAnalytics(data) {
  document.getElementById("payment-count").textContent = formatCount(
    data.payments.total_count,
  );
  document.getElementById("payment-success-rate").textContent =
    `${Number(data.payments.success_rate).toFixed(2)}%`;
  renderCurrencyList(
    document.getElementById("payment-amounts"),
    data.payments.total_amount_by_currency,
  );
  renderStatusList(
    document.getElementById("payment-statuses"),
    data.payments.counts_by_status,
  );
  renderStatusChart(
    document.getElementById("payment-status-chart"),
    data.payments.counts_by_status,
    "Payment status distribution",
  );

  document.getElementById("refund-count").textContent = formatCount(
    data.refunds.total_count,
  );
  renderCurrencyList(
    document.getElementById("refund-amounts"),
    data.refunds.total_amount_by_currency,
  );
  renderStatusList(
    document.getElementById("refund-statuses"),
    data.refunds.counts_by_status,
  );
  renderStatusChart(
    document.getElementById("refund-status-chart"),
    data.refunds.counts_by_status,
    "Refund status distribution",
  );

  document.getElementById("settlement-count").textContent = formatCount(
    data.settlements.total_count,
  );
  renderCurrencyList(
    document.getElementById("settlement-gross"),
    data.settlements.gross_amount_by_currency,
  );
  renderCurrencyList(
    document.getElementById("settlement-net"),
    data.settlements.net_amount_by_currency,
  );
  renderStatusList(
    document.getElementById("settlement-statuses"),
    data.settlements.counts_by_status,
  );
  renderStatusChart(
    document.getElementById("settlement-status-chart"),
    data.settlements.counts_by_status,
    "Settlement status distribution",
  );

  document.getElementById("reconciliation-matched").textContent = formatCount(
    data.reconciliation.matched_runs,
  );
  document.getElementById("reconciliation-mismatched").textContent = formatCount(
    data.reconciliation.mismatched_runs,
  );
  document.getElementById("reconciliation-open").textContent = formatCount(
    data.reconciliation.open_exceptions,
  );
  renderLedger(data.ledger);
}

function toLocalIsoDate(value) {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, "0");
  const day = String(value.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function subtractMonthsClamped(value, months) {
  const targetMonth = value.getMonth() - months;
  const firstOfTargetMonth = new Date(value.getFullYear(), targetMonth, 1);
  const lastDay = new Date(
    firstOfTargetMonth.getFullYear(),
    firstOfTargetMonth.getMonth() + 1,
    0,
  ).getDate();
  return new Date(
    firstOfTargetMonth.getFullYear(),
    firstOfTargetMonth.getMonth(),
    Math.min(value.getDate(), lastDay),
  );
}

function renderMonthlyVolume(months) {
  monthlyVolumeChart.replaceChildren();
  const maximum = Math.max(
    0,
    ...months.map((month) =>
      Object.values(month.amounts).reduce(
        (total, amount) => total + Number(amount || 0),
        0,
      ),
    ),
  );
  if (maximum === 0) {
    monthlyVolumeStatus.textContent = "No payment activity in the last six months.";
    return;
  }

  for (const month of months) {
    const total = Object.values(month.amounts).reduce(
      (sum, amount) => sum + Number(amount || 0),
      0,
    );
    const column = document.createElement("div");
    const amount = document.createElement("span");
    const track = document.createElement("div");
    const bar = document.createElement("span");
    const label = document.createElement("span");
    column.className = "monthly-volume-column";
    amount.className = "monthly-volume-amount";
    track.className = "monthly-volume-track";
    bar.className = "monthly-volume-bar";
    label.className = "monthly-volume-label";
    amount.textContent = formatCurrency("INR", total);
    track.setAttribute("aria-hidden", "true");
    bar.style.height = `${Math.max((total / maximum) * 100, total > 0 ? 3 : 0)}%`;
    track.append(bar);
    label.textContent = month.label;
    column.title = `${month.label}: ${formatCurrency("INR", total)}`;
    column.append(amount, track, label);
    monthlyVolumeChart.append(column);
  }
  monthlyVolumeChart.setAttribute(
    "aria-label",
    months
      .map((month) => {
        const total = Object.values(month.amounts).reduce(
          (sum, amount) => sum + Number(amount || 0),
          0,
        );
        return `${month.label}: ${formatCurrency("INR", total)}`;
      })
      .join("; "),
  );
  monthlyVolumeStatus.textContent = "Successful and unsuccessful payment volume by month.";
}

async function loadMonthlyVolume() {
  const today = new Date();
  const firstMonth = new Date(today.getFullYear(), today.getMonth() - 5, 1);
  const windows = [];
  for (let offset = 0; offset < 6; offset += 1) {
    const monthStart = new Date(
      firstMonth.getFullYear(),
      firstMonth.getMonth() + offset,
      1,
    );
    const monthEnd = new Date(
      monthStart.getFullYear(),
      monthStart.getMonth() + 1,
      0,
    );
    const startDate = toLocalIsoDate(monthStart);
    const endDate = toLocalIsoDate(monthEnd);
    const label = monthStart.toLocaleDateString(undefined, {
      month: "short",
      year: "2-digit",
    });
    windows.push({ startDate, endDate, label });
  }

  monthlyVolumeStatus.textContent = "Loading monthly payment history…";
  try {
    const months = await Promise.all(
      windows.map(async (window) => {
        const params = new URLSearchParams({
          start_date: window.startDate,
          end_date: window.endDate,
        });
        const response = await fetch(`/analytics/payments?${params}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        let payload;
        try {
          payload = await response.json();
        } catch {
          throw new Error(`Monthly analytics failed (HTTP ${response.status}).`);
        }
        if (!response.ok) {
          throw new Error(errorMessageFromResponse(payload, response.status));
        }
        return {
          ...window,
          amounts: payload.total_amount_by_currency ?? {},
        };
      }),
    );
    renderMonthlyVolume(months);
  } catch (error) {
    monthlyVolumeStatus.textContent =
      error instanceof Error
        ? `Monthly trend unavailable: ${error.message}`
        : "Monthly trend unavailable.";
  }
}

function csvCell(value) {
  return `"${String(value ?? "").replaceAll('"', '""')}"`;
}

function downloadReport() {
  if (!currentAnalyticsData) {
    setStatus("Load analytics before exporting a report.", "error");
    return;
  }

  const rows = [["Section", "Metric", "Currency", "Value"]];
  const addAmounts = (section, metric, amounts) => {
    for (const [currency, value] of Object.entries(amounts ?? {})) {
      rows.push([section, metric, currency, value]);
    }
  };
  const addStatuses = (section, statuses) => {
    for (const [status, count] of Object.entries(statuses ?? {})) {
      rows.push([section, status, "", count]);
    }
  };
  const data = currentAnalyticsData;
  rows.push(["Payments", "Total transactions", "", data.payments.total_count]);
  rows.push(["Payments", "Success rate", "", data.payments.success_rate]);
  addAmounts("Payments", "Total amount", data.payments.total_amount_by_currency);
  addStatuses("Payments", data.payments.counts_by_status);
  rows.push(["Refunds", "Total refunds", "", data.refunds.total_count]);
  addAmounts("Refunds", "Total amount", data.refunds.total_amount_by_currency);
  addStatuses("Refunds", data.refunds.counts_by_status);
  rows.push(["Settlements", "Total batches", "", data.settlements.total_count]);
  addAmounts("Settlements", "Gross amount", data.settlements.gross_amount_by_currency);
  addAmounts("Settlements", "Net amount", data.settlements.net_amount_by_currency);
  addStatuses("Settlements", data.settlements.counts_by_status);
  rows.push(["Reconciliation", "Matched runs", "", data.reconciliation.matched_runs]);
  rows.push(["Reconciliation", "Mismatched runs", "", data.reconciliation.mismatched_runs]);
  rows.push(["Reconciliation", "Open exceptions", "", data.reconciliation.open_exceptions]);
  for (const [currency, totals] of Object.entries(data.ledger ?? {})) {
    rows.push(["Ledger", "Debits", currency, totals.debit_total]);
    rows.push(["Ledger", "Credits", currency, totals.credit_total]);
  }

  const csv = rows.map((row) => row.map(csvCell).join(",")).join("\r\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  const link = document.createElement("a");
  const objectUrl = URL.createObjectURL(blob);
  link.href = objectUrl;
  link.download = `upi-operations-${toLocalIsoDate(new Date())}.csv`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
}

function errorMessageFromResponse(payload, status) {
  if (typeof payload?.detail === "string" && payload.detail.trim()) {
    return payload.detail;
  }
  return `Analytics request failed (HTTP ${status}).`;
}

async function loadAnalytics({ silent = false } = {}) {
  const requestId = ++analyticsRequestId;
  if (!silent) currentAnalyticsData = null;
  const startDate = startDateInput.value;
  const endDate = endDateInput.value;
  if (startDate && endDate && startDate > endDate) {
    if (silent) {
      setRefreshStatus("Refresh skipped: invalid date range", "error");
      return;
    }
    applyButton.disabled = false;
    resetButton.disabled = false;
    emptyState.hidden = true;
    dashboardContent.hidden = true;
    setStatus("The start date must be on or before the end date.", "error");
    return;
  }

  const params = new URLSearchParams();
  if (startDate) params.set("start_date", startDate);
  if (endDate) params.set("end_date", endDate);
  const query = params.toString();
  const url = `/analytics/overview${query ? `?${query}` : ""}`;

  if (!silent) {
    applyButton.disabled = true;
    resetButton.disabled = true;
    dashboardContent.hidden = true;
    emptyState.hidden = true;
    setStatus("Loading analytics…");
  }

  try {
    const response = await fetch(url, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (requestId !== analyticsRequestId) return;
    if (silent && response.status === 401) {
      window.location.replace("/signin?next=%2Fdashboard");
      return;
    }
    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error(`Analytics request failed (HTTP ${response.status}).`);
    }
    if (requestId !== analyticsRequestId) return;
    if (!response.ok) {
      throw new Error(errorMessageFromResponse(data, response.status));
    }

    renderAnalytics(data);
    if (hasAnalytics(data)) {
      dashboardContent.hidden = false;
      currentAnalyticsData = data;
      if (silent) {
        setRefreshStatus(`Updated ${new Date().toLocaleTimeString()}`);
      } else {
        setStatus("Analytics loaded.", "success");
        loadMonthlyVolume();
      }
    } else {
      currentAnalyticsData = data;
      if (silent) {
        dashboardContent.hidden = true;
        emptyState.hidden = false;
        setRefreshStatus(`Updated ${new Date().toLocaleTimeString()}`);
      } else {
        emptyState.hidden = false;
        setStatus("");
      }
    }
  } catch (error) {
    if (requestId !== analyticsRequestId) return;
    if (silent) {
      setRefreshStatus(
        error instanceof Error
          ? `Refresh failed: ${error.message}`
          : "Analytics refresh failed.",
        "error",
      );
    } else {
      emptyState.hidden = true;
      dashboardContent.hidden = true;
      setStatus(
        error instanceof Error ? error.message : "Unable to load analytics.",
        "error",
      );
    }
  } finally {
    if (!silent && requestId === analyticsRequestId) {
      applyButton.disabled = false;
      resetButton.disabled = false;
    }
  }
}

filterForm.addEventListener("submit", (event) => {
  event.preventDefault();
  loadAnalytics();
});

resetButton.addEventListener("click", () => {
  startDateInput.value = "";
  endDateInput.value = "";
  loadAnalytics();
});

document.querySelectorAll("[data-range-days], [data-range-months]").forEach((button) => {
  button.addEventListener("click", () => {
    const days = button.dataset.rangeDays;
    if (days === "all") {
      startDateInput.value = "";
      endDateInput.value = "";
    } else {
      const today = new Date();
      const start = button.dataset.rangeMonths
        ? subtractMonthsClamped(today, Number(button.dataset.rangeMonths))
        : new Date(today.getFullYear(), today.getMonth(), today.getDate() - Number(days) + 1);
      startDateInput.value = toLocalIsoDate(start);
      endDateInput.value = toLocalIsoDate(today);
    }
    loadAnalytics();
  });
});

exportButton.addEventListener("click", downloadReport);

let analyticsRefreshTimer = null;
function startAnalyticsPolling() {
  if (analyticsRefreshTimer !== null) return;
  analyticsRefreshTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") {
      loadAnalytics({ silent: true });
    }
  }, 15000);
}

async function initializeDashboard() {
  if (!dashboardAuthEnabled) {
    sessionUsername.textContent = "Local demo mode";
    signOutButton.hidden = true;
    setStatus("Loading payment analytics…", "loading");
    loadAnalytics();
    startAnalyticsPolling();
    return;
  }

  setStatus("Checking your sign-in session…", "loading");
  try {
    const response = await fetch("/auth/session", {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (response.status === 401) {
      window.location.replace("/signin?next=%2Fdashboard");
      return;
    }
    if (!response.ok) {
      throw new Error(`Session check failed (HTTP ${response.status}).`);
    }
    const session = await response.json();
    if (session?.authenticated !== true || typeof session.username !== "string") {
      window.location.replace("/signin?next=%2Fdashboard");
      return;
    }
    sessionUsername.textContent = session.username;
    loadAnalytics();
    startAnalyticsPolling();
  } catch (error) {
    setStatus(
      error instanceof Error ? error.message : "Unable to verify your session.",
      "error",
    );
  }
}

signOutButton.addEventListener("click", async () => {
  signOutButton.disabled = true;
  try {
    const response = await fetch("/auth/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    if (!response.ok) {
      throw new Error(`Sign-out failed (HTTP ${response.status}).`);
    }
    window.location.replace("/signin");
  } catch (error) {
    signOutButton.disabled = false;
    setStatus(
      error instanceof Error ? error.message : "Unable to sign out.",
      "error",
    );
  }
});

initializeDashboard();

const fraudForm = document.getElementById("fraud-predict-form");
const fraudTransactionInput = document.getElementById("fraud-transaction-id");
const fraudModelVersionInput = document.getElementById("fraud-model-version");
const fraudPredictButton = document.getElementById("fraud-predict-button");
const fraudResetButton = document.getElementById("fraud-reset-button");
const fraudStatus = document.getElementById("fraud-predict-status");
const fraudResult = document.getElementById("fraud-result");
const fraudProbabilityEl = document.getElementById("fraud-probability");
const fraudPredictedClassEl = document.getElementById("fraud-predicted-class");
const fraudRiskCategoryEl = document.getElementById("fraud-risk-category");
const fraudModelVersionEl = document.getElementById(
  "fraud-result-model-version",
);
const fraudModelNameEl = document.getElementById("fraud-result-model-name");
const fraudTimestampEl = document.getElementById("fraud-prediction-timestamp");
const fraudDisclaimerEl = document.getElementById("fraud-result-disclaimer");

const FRAUD_INITIAL_STATUS =
  "Enter a transaction ID and model version, then click Predict.";

function setFraudStatus(message, state = "") {
  fraudStatus.textContent = message;
  fraudStatus.className = `fraud-status${state ? ` is-${state}` : ""}`;
}

function formatFraudProbability(value) {
  const probability = Number(value);
  if (!Number.isFinite(probability)) {
    return "—";
  }
  return `${(probability * 100).toFixed(2)}% (${probability.toFixed(4)})`;
}

function formatPredictedClass(value) {
  if (value === 1) {
    return "1 (Flagged)";
  }
  if (value === 0) {
    return "0 (Not flagged)";
  }
  return value == null ? "—" : String(value);
}

function formatPredictionTimestamp(value) {
  if (!value) {
    return "—";
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return String(value);
  }
  return parsed.toLocaleString();
}

function riskBadgeClass(category) {
  const normalized = String(category ?? "")
    .trim()
    .toLowerCase();
  if (
    normalized === "low" ||
    normalized === "medium" ||
    normalized === "high" ||
    normalized === "critical"
  ) {
    return `risk-badge risk-badge-${normalized}`;
  }
  return "risk-badge";
}

function extractApiDetail(payload) {
  if (typeof payload?.detail === "string" && payload.detail.trim()) {
    return payload.detail.trim();
  }
  if (Array.isArray(payload?.detail)) {
    const messages = payload.detail
      .map((item) => (typeof item?.msg === "string" ? item.msg.trim() : ""))
      .filter(Boolean);
    if (messages.length > 0) {
      return messages.join("; ");
    }
  }
  return "";
}

function fraudErrorMessage(payload, status, modelVersion) {
  const detail = extractApiDetail(payload);
  if (status === 404) {
    if (detail === "Payment transaction not found") {
      return "Transaction not found. Verify the transaction ID exists and try again.";
    }
    return detail
      ? `Model version "${modelVersion}" is unavailable (${detail}). Ensure a trained model artifact exists.`
      : `Model version "${modelVersion}" is unavailable. Ensure a trained model artifact exists.`;
  }
  if (status === 503) {
    return (
      detail ||
      "Fraud demonstration model artifact is unavailable or invalid. Model training must be performed separately."
    );
  }
  if (detail) {
    return detail;
  }
  return `Fraud prediction request failed (HTTP ${status}).`;
}

function renderFraudPrediction(data) {
  fraudProbabilityEl.textContent = formatFraudProbability(
    data.fraud_probability,
  );
  fraudPredictedClassEl.textContent = formatPredictedClass(
    data.predicted_class,
  );
  const category = data.risk_category ? String(data.risk_category) : "—";
  fraudRiskCategoryEl.textContent = category;
  fraudRiskCategoryEl.className = riskBadgeClass(category);
  fraudModelVersionEl.textContent = data.model_version
    ? String(data.model_version)
    : "—";
  fraudModelNameEl.textContent = data.model_name
    ? String(data.model_name)
    : "—";
  fraudTimestampEl.textContent = formatPredictionTimestamp(
    data.prediction_timestamp,
  );
  const calibrationNote = data.probability_is_calibrated
    ? "The probability is marked as calibrated."
    : "The probability is not calibrated.";
  fraudDisclaimerEl.textContent = [
    data.disclaimer ? String(data.disclaimer) : "Synthetic demonstration model.",
    calibrationNote,
    "This result is analytics-only and does not affect payment authorization.",
  ].join(" ");
  fraudResult.hidden = false;
}

function resetFraudInsights() {
  fraudTransactionInput.value = "";
  fraudModelVersionInput.value = "";
  fraudResult.hidden = true;
  fraudDisclaimerEl.textContent = "";
  setFraudStatus(FRAUD_INITIAL_STATUS);
}

async function runFraudPrediction() {
  const rawTransactionId = fraudTransactionInput.value.trim();
  const modelVersion = fraudModelVersionInput.value.trim();
  const transactionId = Number(rawTransactionId);

  if (
    !/^\d+$/.test(rawTransactionId) ||
    !Number.isSafeInteger(transactionId) ||
    transactionId <= 0
  ) {
    fraudResult.hidden = true;
    setFraudStatus(
      "Enter a valid positive integer Transaction ID (e.g. 917).",
      "error",
    );
    fraudTransactionInput.focus();
    return;
  }

  if (!modelVersion) {
    fraudResult.hidden = true;
    setFraudStatus("Enter a Model version (e.g. 1.0.0).", "error");
    fraudModelVersionInput.focus();
    return;
  }

  if (!/^\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?$/.test(modelVersion)) {
    fraudResult.hidden = true;
    setFraudStatus("Enter a semantic model version such as 1.0.0.", "error");
    fraudModelVersionInput.focus();
    return;
  }

  const params = new URLSearchParams({ model_version: modelVersion });
  const url = `/analytics/fraud/predictions/${encodeURIComponent(
    String(transactionId),
  )}?${params.toString()}`;

  fraudPredictButton.disabled = true;
  fraudResetButton.disabled = true;
  fraudResult.hidden = true;
  setFraudStatus("Running synthetic fraud prediction…", "loading");

  try {
    const response = await fetch(url, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      if (!response.ok) {
        throw new Error(
          `Fraud prediction request failed (HTTP ${response.status}).`,
        );
      }
      throw new Error("Received an invalid response from the prediction API.");
    }

    if (!response.ok) {
      throw new Error(
        fraudErrorMessage(payload, response.status, modelVersion),
      );
    }

    if (
      typeof payload?.fraud_probability !== "number" ||
      !Number.isFinite(payload.fraud_probability) ||
      payload.fraud_probability < 0 ||
      payload.fraud_probability > 1
    ) {
      throw new Error(
        "Received an invalid fraud probability from the prediction API.",
      );
    }

    if (
      payload.is_synthetic_demonstration !== true ||
      typeof payload.probability_is_calibrated !== "boolean"
    ) {
      throw new Error("Prediction metadata is missing or invalid.");
    }

    renderFraudPrediction(payload);
    setFraudStatus(
      "Synthetic prediction loaded. Adjust inputs to run another prediction.",
      "success",
    );
  } catch (error) {
    fraudResult.hidden = true;
    setFraudStatus(
      error instanceof Error
        ? error.message
        : "Unable to run synthetic fraud prediction.",
      "error",
    );
  } finally {
    fraudPredictButton.disabled = false;
    fraudResetButton.disabled = false;
  }
}

if (fraudForm) {
  fraudForm.addEventListener("submit", (event) => {
    event.preventDefault();
    runFraudPrediction();
  });
}

if (fraudResetButton) {
  fraudResetButton.addEventListener("click", () => {
    resetFraudInsights();
  });
}
