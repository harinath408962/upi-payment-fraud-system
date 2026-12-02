const filterForm = document.getElementById("date-filter");
const startDateInput = document.getElementById("start-date");
const endDateInput = document.getElementById("end-date");
const resetButton = document.getElementById("reset-dates");
const statusBanner = document.getElementById("dashboard-status");
const emptyState = document.getElementById("empty-state");
const dashboardContent = document.getElementById("dashboard-content");
const applyButton = filterForm.querySelector('button[type="submit"]');

function setStatus(message, state = "") {
  statusBanner.textContent = message;
  statusBanner.className = `status-banner${state ? ` is-${state}` : ""}`;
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

function errorMessageFromResponse(payload, status) {
  if (typeof payload?.detail === "string" && payload.detail.trim()) {
    return payload.detail;
  }
  return `Analytics request failed (HTTP ${status}).`;
}

async function loadAnalytics() {
  const startDate = startDateInput.value;
  const endDate = endDateInput.value;
  if (startDate && endDate && startDate > endDate) {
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

  applyButton.disabled = true;
  resetButton.disabled = true;
  dashboardContent.hidden = true;
  emptyState.hidden = true;
  setStatus("Loading analytics…");

  try {
    const response = await fetch(url, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error(`Analytics request failed (HTTP ${response.status}).`);
    }
    if (!response.ok) {
      throw new Error(errorMessageFromResponse(data, response.status));
    }

    renderAnalytics(data);
    if (hasAnalytics(data)) {
      dashboardContent.hidden = false;
      setStatus("Analytics loaded.", "success");
    } else {
      emptyState.hidden = false;
      setStatus("");
    }
  } catch (error) {
    emptyState.hidden = true;
    dashboardContent.hidden = true;
    setStatus(
      error instanceof Error ? error.message : "Unable to load analytics.",
      "error",
    );
  } finally {
    applyButton.disabled = false;
    resetButton.disabled = false;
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

loadAnalytics();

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
const fraudTimestampEl = document.getElementById("fraud-prediction-timestamp");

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
  fraudTimestampEl.textContent = formatPredictionTimestamp(
    data.prediction_timestamp,
  );
  fraudResult.hidden = false;
}

function resetFraudInsights() {
  fraudTransactionInput.value = "";
  fraudModelVersionInput.value = "";
  fraudResult.hidden = true;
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
