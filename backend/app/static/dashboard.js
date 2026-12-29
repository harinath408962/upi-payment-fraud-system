(() => {
  "use strict";

  const C = window.UPICharts;
  const dashboardAuthEnabled =
    document.querySelector('meta[name="dashboard-auth-enabled"]')?.content !== "false";

  // Elements
  const filterForm = document.getElementById("global-filter-form");
  const startDateInput = document.getElementById("start-date");
  const endDateInput = document.getElementById("end-date");
  const granularitySelect = document.getElementById("granularity-select");
  const statusFilter = document.getElementById("status-filter");
  const merchantFilter = document.getElementById("merchant-filter");
  const applyBtn = document.getElementById("apply-filters");
  const resetBtn = document.getElementById("reset-dates");
  const refreshBtn = document.getElementById("refresh-button");
  const exportBtn = document.getElementById("export-report");
  const liveRefreshStatus = document.getElementById("live-refresh-status");
  const themeToggle = document.getElementById("theme-toggle");
  const statusBanner = document.getElementById("dashboard-status");
  const emptyState = document.getElementById("empty-state");
  const dashboardContent = document.getElementById("dashboard-content");
  const lastUpdatedEl = document.getElementById("last-updated");
  const sessionUsername = document.getElementById("session-username");
  const signOutButton = document.getElementById("sign-out-button");

  const STATUS_COLORS = {
    SUCCESS: "#16a34a",
    SETTLED: "#16a34a",
    MATCHED: "#16a34a",
    DELIVERED: "#16a34a",
    PROCESSED: "#16a34a",
    FAILED: "#dc2626",
    MISMATCHED: "#dc2626",
    CANCELLED: "#94a3b8",
    PENDING: "#d97706",
    PROCESSING: "#2563eb",
    CREATED: "#64748b",
    REQUESTED: "#7c3aed",
    LOW: "#16a34a",
    MEDIUM: "#d97706",
    HIGH: "#ea580c",
    CRITICAL: "#dc2626",
  };

  let analyticsRequestId = 0;
  let currentDashboardData = null;
  let explorerState = { entity: "payments", page: 1, pageSize: 12, search: "", totalPages: 1 };
  let merchantsLoaded = false;

  function setRefreshStatus(message, state = "") {
    if (!liveRefreshStatus) return;
    liveRefreshStatus.className = `live-refresh-label${state ? ` is-${state}` : ""}`;
    const dot = document.createElement("i");
    dot.setAttribute("aria-hidden", "true");
    liveRefreshStatus.replaceChildren(dot, document.createTextNode(message));
  }

  function subtractMonthsClamped(value, months) {
    const targetMonth = value.getMonth() - months;
    const firstOfTarget = new Date(value.getFullYear(), targetMonth, 1);
    const lastDay = new Date(firstOfTarget.getFullYear(), firstOfTarget.getMonth() + 1, 0).getDate();
    return new Date(firstOfTarget.getFullYear(), firstOfTarget.getMonth(), Math.min(value.getDate(), lastDay));
  }

  function csvCell(value) {
    return `"${String(value ?? "").replaceAll('"', '""')}"`;
  }

  function downloadReport() {
    if (!currentDashboardData) {
      setStatus("Load analytics before exporting a report.", "error");
      return;
    }
    const d = currentDashboardData;
    const k = d.kpis || {};
    const cur = d.meta?.primary_currency || "INR";
    const rows = [["Section", "Metric", "Currency", "Value"]];
    rows.push(["Payments", "Total transactions", "", k.total_transactions ?? 0]);
    rows.push(["Payments", "Successful transactions", "", k.successful_transactions ?? 0]);
    rows.push(["Payments", "Failed transactions", "", k.failed_transactions ?? 0]);
    rows.push(["Payments", "Pending transactions", "", k.pending_transactions ?? 0]);
    rows.push(["Payments", "Success rate (%)", "", k.payment_success_rate ?? 0]);
    rows.push(["Payments", "Total value", cur, moneyForPrimary(k.total_transaction_value, cur)]);
    rows.push(["Payments", "Successful value", cur, moneyForPrimary(k.total_successful_value, cur)]);
    for (const [st, cnt] of Object.entries(d.payments?.counts_by_status || {})) {
      rows.push(["Payments Status", st, "", cnt]);
    }
    rows.push(["Refunds", "Total refunds", "", d.refunds?.total_count ?? 0]);
    rows.push(["Refunds", "Total refund amount", cur, moneyForPrimary(k.total_refund_amount, cur)]);
    rows.push(["Refunds", "Refund rate (%)", "", d.refunds?.refund_pct_of_successful_payments ?? 0]);
    for (const [st, cnt] of Object.entries(d.refunds?.counts_by_status || {})) {
      rows.push(["Refunds Status", st, "", cnt]);
    }
    rows.push(["Settlements", "Total batches", "", d.settlements?.total_count ?? 0]);
    rows.push(["Settlements", "Gross amount", cur, d.settlements?.gross_amount ?? "0.00"]);
    rows.push(["Settlements", "Net amount", cur, d.settlements?.net_amount ?? "0.00"]);
    rows.push(["Reconciliation", "Total runs", "", d.reconciliation?.total_runs ?? 0]);
    rows.push(["Reconciliation", "Matched runs", "", d.reconciliation?.matched_runs ?? 0]);
    rows.push(["Reconciliation", "Mismatched runs", "", d.reconciliation?.mismatched_runs ?? 0]);
    rows.push(["Reconciliation", "Open exceptions", "", d.reconciliation?.open_exceptions ?? 0]);
    rows.push(["Ledger", "Total debits", cur, d.ledger?.total_debit ?? "0.00"]);
    rows.push(["Ledger", "Total credits", cur, d.ledger?.total_credit ?? "0.00"]);
    rows.push(["Ledger", "Balanced", "", d.ledger?.is_balanced ? "YES" : "NO"]);
    rows.push(["Outbox", "Total events", "", d.operations?.outbox?.total ?? 0]);
    rows.push(["Inbox", "Total events", "", d.operations?.inbox?.total ?? 0]);
    rows.push(["Webhooks", "Total receipts", "", d.operations?.webhooks?.total ?? 0]);

    const csv = rows.map((row) => row.map(csvCell).join(",")).join("\r\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    const link = document.createElement("a");
    const url = URL.createObjectURL(blob);
    link.href = url;
    link.download = `upi-operations-${toIsoDate(new Date())}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  // ---- Theme ----
  const savedTheme = localStorage.getItem("upi_dashboard_theme") || "light";
  document.documentElement.setAttribute("data-theme", savedTheme);
  if (themeToggle) {
    themeToggle.addEventListener("click", () => {
      const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem("upi_dashboard_theme", next);
    });
  }

  // ---- Formatters ----
  function fmtInt(v) {
    return new Intl.NumberFormat("en-IN").format(Number(v) || 0);
  }

  function fmtMoney(v, currency = "INR") {
    const n = Number(v);
    if (!Number.isFinite(n)) return `${currency} ${v ?? "0.00"}`;
    try {
      return new Intl.NumberFormat("en-IN", {
        style: "currency",
        currency,
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      }).format(n);
    } catch {
      return `${currency} ${n.toFixed(2)}`;
    }
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString("en-IN", {
      year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
  }

  function moneyForPrimary(map, currency = "INR") {
    if (!map || typeof map !== "object") return 0;
    return Number(map[currency] ?? Object.values(map)[0] ?? 0) || 0;
  }

  function setStatus(msg, state = "") {
    statusBanner.textContent = msg;
    statusBanner.className = `status-banner${state ? ` is-${state}` : ""}`;
  }

  function setDelta(elId, pctVal, fallback, invertGood = false, unit = "%") {
    const el = document.getElementById(elId);
    if (!el) return;
    el.className = "kpi-delta";
    if (pctVal === null || pctVal === undefined) {
      el.textContent = fallback;
      return;
    }
    const sign = pctVal > 0 ? "+" : "";
    el.textContent = `${sign}${pctVal}${unit} vs prior period`;
    if (pctVal > 0) el.classList.add(invertGood ? "is-down" : "is-up");
    if (pctVal < 0) el.classList.add(invertGood ? "is-up" : "is-down");
  }

  function buildFilterParams() {
    const p = new URLSearchParams();
    if (startDateInput.value) p.set("start_date", startDateInput.value);
    if (endDateInput.value) p.set("end_date", endDateInput.value);
    if (statusFilter.value) p.set("status", statusFilter.value);
    if (merchantFilter.value) p.set("merchant_id", merchantFilter.value);
    if (granularitySelect.value) p.set("granularity", granularitySelect.value);
    return p;
  }

  // ---- Render Dashboard ----
  function populateMerchants(merchants) {
    if (!merchantFilter) return;
    const prev = merchantFilter.value;
    merchantFilter.replaceChildren();
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All Merchants";
    merchantFilter.appendChild(allOpt);
    for (const m of merchants || []) {
      const opt = document.createElement("option");
      opt.value = String(m.merchant_id);
      opt.textContent = `${m.merchant_name} (${fmtInt(m.transaction_count)} tx)`;
      merchantFilter.appendChild(opt);
    }
    merchantFilter.value = prev;
    merchantsLoaded = true;
  }

  function renderDashboard(data) {
    const cur = data.meta?.primary_currency || "INR";
    const k = data.kpis;
    const cmp = data.comparison || {};
    const pTs = data.payments?.time_series || [];

    if (!merchantsLoaded || (data.merchants && data.merchants.length > 0 && merchantFilter.options.length <= 1)) {
      populateMerchants(data.merchants);
    }

    // 8 KPI cards
    document.getElementById("kpi-total-tx").textContent = fmtInt(k.total_transactions);
    document.getElementById("kpi-success-tx").textContent = fmtInt(k.successful_transactions);
    document.getElementById("kpi-failed-tx").textContent = fmtInt(k.failed_transactions);
    document.getElementById("kpi-pending-tx").textContent = fmtInt(k.pending_transactions);
    document.getElementById("kpi-total-val").textContent = fmtMoney(moneyForPrimary(k.total_transaction_value, cur), cur);
    document.getElementById("kpi-success-val").textContent = fmtMoney(moneyForPrimary(k.total_successful_value, cur), cur);
    document.getElementById("kpi-refund-val").textContent = fmtMoney(moneyForPrimary(k.total_refund_amount, cur), cur);
    document.getElementById("kpi-success-rate").textContent = `${Number(k.payment_success_rate).toFixed(2)}%`;

    setDelta("kpi-delta-total-tx", cmp.total_transactions_pct, `${fmtInt(k.created_transactions)} created · ${fmtInt(k.cancelled_transactions)} cancelled`);
    setDelta("kpi-delta-success-tx", cmp.successful_transactions_pct, "Completed payments");
    setDelta("kpi-delta-failed-tx", cmp.failed_transactions_pct, "Declined / failed", true);
    setDelta("kpi-delta-pending-tx", cmp.pending_transactions_pct, "Awaiting confirmation", true);
    setDelta("kpi-delta-total-val", cmp.total_transaction_value_pct, `Avg ${fmtMoney(moneyForPrimary(k.average_transaction_value, cur), cur)}`);
    setDelta("kpi-delta-success-val", cmp.total_successful_value_pct, "Captured payment value");
    setDelta("kpi-delta-refund-val", cmp.total_refund_amount_pct, `${fmtInt(k.total_refund_count)} refunds · ${Number(k.refund_rate_pct).toFixed(2)}% ratio`, true);
    setDelta("kpi-delta-success-rate", cmp.success_rate_pts, "SUCCESS ÷ Total transactions", false, " pts");

    // Sparklines
    C.renderSparkline(document.getElementById("spark-total-tx"), pTs.map((d) => d.total_count), "#2563eb");
    C.renderSparkline(document.getElementById("spark-success-tx"), pTs.map((d) => d.success_count), "#16a34a");
    C.renderSparkline(document.getElementById("spark-failed-tx"), pTs.map((d) => d.failed_count), "#dc2626");
    C.renderSparkline(document.getElementById("spark-total-val"), pTs.map((d) => Number(d.total_amount)), "#0d9488");

    // B. Payment Analytics
    const pLabels = pTs.map((d) => d.bucket);
    C.renderLineAreaChart(document.getElementById("chart-payment-volume"), {
      labels: pLabels,
      series: [
        { label: "Total", values: pTs.map((d) => d.total_count), color: "#2563eb" },
        { label: "Success", values: pTs.map((d) => d.success_count), color: "#16a34a" },
        { label: "Failed", values: pTs.map((d) => d.failed_count), color: "#dc2626", area: false },
      ],
      formatValue: (v) => fmtInt(v),
      emptyMessage: "No payment volume in selected date range",
    });

    C.renderDonutChart(document.getElementById("chart-payment-status"), {
      centerLabel: "Payments",
      segments: Object.entries(data.payments?.counts_by_status || {}).map(([st, cnt]) => ({
        label: st, value: cnt, color: STATUS_COLORS[st] || "#64748b",
      })),
      onSegmentClick: (seg) => {
        statusFilter.value = statusFilter.value === seg.label ? "" : seg.label;
        loadAll();
      },
    });

    C.renderLineAreaChart(document.getElementById("chart-payment-value"), {
      labels: pLabels,
      isCurrency: true,
      currency: cur,
      series: [
        { label: "Initiated Value", values: pTs.map((d) => Number(d.total_amount)), color: "#0d9488" },
        { label: "Successful Value", values: pTs.map((d) => Number(d.success_amount)), color: "#16a34a" },
      ],
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No payment value in selected date range",
    });

    C.renderBarChart(document.getElementById("chart-payment-compare"), {
      labels: pLabels,
      series: [
        { label: "Success", values: pTs.map((d) => d.success_count), color: "#16a34a" },
        { label: "Failed", values: pTs.map((d) => d.failed_count), color: "#dc2626" },
        { label: "Pending", values: pTs.map((d) => d.pending_count), color: "#d97706" },
      ],
      formatValue: (v) => fmtInt(v),
      emptyMessage: "No comparison data for this period",
    });

    const hist = data.payments?.amount_distribution || [];
    C.renderBarChart(document.getElementById("chart-amount-histogram"), {
      labels: hist.map((h) => h.label),
      series: [{ label: "Transactions", values: hist.map((h) => h.count), color: "#2563eb" }],
      formatValue: (v) => fmtInt(v),
      showLegend: false,
      emptyMessage: "No transaction amounts to distribute",
    });

    const att = data.payments?.attempt_analytics || {};
    document.getElementById("att-total").textContent = fmtInt(att.total_attempts);
    document.getElementById("att-multi").textContent = fmtInt(att.transactions_with_multiple_attempts);
    document.getElementById("att-retries").textContent = fmtInt(att.total_retries);
    document.getElementById("att-recovered").textContent = fmtInt(att.recovered_after_retry_count);
    const attDist = att.attempts_distribution || [];
    C.renderBarChart(document.getElementById("chart-attempts-dist"), {
      labels: attDist.map((d) => `${d.label} attempt${d.label === "1" ? "" : "s"}`),
      series: [{ label: "Transactions", values: attDist.map((d) => d.count), color: "#7c3aed" }],
      height: 175,
      formatValue: (v) => fmtInt(v),
      showLegend: false,
      emptyMessage: "No payment attempts recorded",
    });

    const merch = (data.merchants || []).slice(0, 10);
    C.renderHorizontalBarChart(document.getElementById("chart-merchants"), {
      items: merch.map((m) => ({
        label: m.merchant_name,
        value: Number(m.total_amount) || 0,
        color: m.success_rate >= 70 ? "#16a34a" : m.success_rate >= 40 ? "#d97706" : "#dc2626",
        sublabel: `${fmtInt(m.transaction_count)} tx · ${m.success_rate}% success · ${fmtInt(m.failed_count)} failed`,
      })),
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No merchant transaction activity",
    });

    // C. Refunds
    const ref = data.refunds || {};
    const refCounts = ref.counts_by_status || {};
    document.getElementById("ref-total").textContent = fmtInt(ref.total_count);
    document.getElementById("ref-success").textContent = fmtInt(refCounts.SUCCESS);
    document.getElementById("ref-failed").textContent = fmtInt(refCounts.FAILED);
    document.getElementById("ref-pct").textContent = `${Number(ref.refund_pct_of_successful_payments || 0).toFixed(2)}%`;
    document.getElementById("ref-avg-hrs").textContent = ref.avg_completion_hours != null ? `${ref.avg_completion_hours}h` : "—";

    const rTs = ref.time_series || [];
    C.renderLineAreaChart(document.getElementById("chart-refund-trend"), {
      labels: rTs.map((d) => d.bucket),
      isCurrency: true,
      currency: cur,
      series: [{ label: "Refund Amount", values: rTs.map((d) => Number(d.amount)), color: "#7c3aed" }],
      formatValue: (v) => fmtMoney(v, cur),
      showLegend: false,
      emptyMessage: "No refund activity in this range",
    });
    C.renderDonutChart(document.getElementById("chart-refund-status"), {
      centerLabel: "Refunds",
      segments: Object.entries(refCounts).map(([st, cnt]) => ({
        label: st, value: cnt, color: STATUS_COLORS[st] || "#64748b",
      })),
      emptyMessage: "No refunds recorded",
    });

    // D. Settlements
    const set = data.settlements || {};
    document.getElementById("set-batches").textContent = fmtInt(set.total_count);
    document.getElementById("set-gross").textContent = fmtMoney(set.gross_amount, cur);
    document.getElementById("set-adj").textContent = fmtMoney(set.adjustment_amount, cur);
    document.getElementById("set-settled").textContent = fmtMoney(set.settled_amount, cur);
    document.getElementById("set-pending").textContent = fmtMoney(set.pending_amount, cur);
    document.getElementById("set-avg-hrs").textContent = set.avg_settlement_hours != null ? `${set.avg_settlement_hours}h` : "—";

    const sTs = set.time_series || [];
    C.renderBarChart(document.getElementById("chart-settlement-trend"), {
      labels: sTs.map((d) => d.bucket),
      isCurrency: true,
      currency: cur,
      series: [
        { label: "Gross", values: sTs.map((d) => Number(d.gross_amount)), color: "#2563eb" },
        { label: "Net", values: sTs.map((d) => Number(d.net_amount)), color: "#16a34a" },
      ],
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No settlement batches in this range",
    });
    C.renderDonutChart(document.getElementById("chart-settlement-status"), {
      centerLabel: "Batches",
      segments: Object.entries(set.counts_by_status || {}).map(([st, cnt]) => ({
        label: st, value: cnt, color: STATUS_COLORS[st] || "#64748b",
      })),
      emptyMessage: "No settlements recorded",
    });

    const batches = (set.recent_batches || []).slice(0, 8).reverse();
    C.renderBarChart(document.getElementById("chart-settlement-batches"), {
      labels: batches.map((b) => `#${b.settlement_id}`),
      isCurrency: true,
      currency: cur,
      series: [
        { label: "Gross", values: batches.map((b) => Number(b.gross_amount)), color: "#64748b" },
        { label: "Net", values: batches.map((b) => Number(b.net_amount)), color: "#0d9488" },
      ],
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No settlement batches to compare",
    });

    const recov = set.recovery_summary || {};
    C.renderHorizontalBarChart(document.getElementById("recovery-summary"), {
      items: [
        {
          label: "Recovered Amount",
          value: Number(recov.total_recovered_amount || 0),
          maxValue: Math.max(1, Number(recov.total_recovery_amount || 1)),
          color: "#16a34a",
          sublabel: `of ${fmtMoney(recov.total_recovery_amount || 0, cur)} total clawback across ${fmtInt(recov.total_recoveries)} recoveries`,
        },
        {
          label: "Open Recoveries",
          value: Number(recov.counts_by_status?.OPEN || 0),
          maxValue: Math.max(1, Number(recov.total_recoveries || 1)),
          color: "#dc2626",
        },
        {
          label: "Partially Recovered",
          value: Number(recov.counts_by_status?.PARTIALLY_RECOVERED || 0),
          maxValue: Math.max(1, Number(recov.total_recoveries || 1)),
          color: "#d97706",
        },
        {
          label: "Fully Recovered",
          value: Number(recov.counts_by_status?.RECOVERED || 0),
          maxValue: Math.max(1, Number(recov.total_recoveries || 1)),
          color: "#16a34a",
        },
      ],
      formatValue: (v, item) => (item.label === "Recovered Amount" ? fmtMoney(v, cur) : fmtInt(v)),
      emptyMessage: "No post-settlement merchant recoveries",
    });

    // E. Double-Entry Ledger
    const led = data.ledger || {};
    document.getElementById("led-debit").textContent = fmtMoney(led.total_debit, cur);
    document.getElementById("led-credit").textContent = fmtMoney(led.total_credit, cur);
    const balEl = document.getElementById("led-balanced");
    balEl.textContent = led.is_balanced ? "BALANCED (Dr = Cr)" : "IMBALANCED";
    balEl.className = led.is_balanced ? "txt-green" : "txt-red";

    const lTs = led.time_series || [];
    C.renderLineAreaChart(document.getElementById("chart-ledger-trend"), {
      labels: lTs.map((d) => d.bucket),
      isCurrency: true,
      currency: cur,
      series: [
        { label: "Payments", values: lTs.map((d) => Number(d.payment_amount)), color: "#16a34a" },
        { label: "Refunds", values: lTs.map((d) => Number(d.refund_amount)), color: "#7c3aed" },
        { label: "Settlements", values: lTs.map((d) => Number(d.settlement_amount)), color: "#2563eb" },
      ],
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No ledger postings in this range",
    });

    const pTypes = led.by_posting_type || [];
    C.renderBarChart(document.getElementById("chart-ledger-posting"), {
      labels: pTypes.map((p) => p.posting_type),
      isCurrency: true,
      currency: cur,
      series: [
        { label: "Debits", values: pTypes.map((p) => Number(p.debit_total)), color: "#dc2626" },
        { label: "Credits", values: pTypes.map((p) => Number(p.credit_total)), color: "#16a34a" },
      ],
      formatValue: (v) => fmtMoney(v, cur),
      emptyMessage: "No ledger posting types recorded",
    });

    const aTypes = led.by_account_type || [];
    C.renderHorizontalBarChart(document.getElementById("chart-ledger-accounts"), {
      items: aTypes.map((a) => ({
        label: a.account_type,
        value: Math.abs(Number(a.net_credit_minus_debit) || 0),
        color: Number(a.net_credit_minus_debit) >= 0 ? "#16a34a" : "#dc2626",
        sublabel: `Dr ${fmtMoney(a.debit_total, cur)} · Cr ${fmtMoney(a.credit_total, cur)}`,
      })),
      formatValue: (_, it) => {
        const raw = aTypes.find((x) => x.account_type === it.label)?.net_credit_minus_debit || 0;
        return fmtMoney(raw, cur);
      },
      emptyMessage: "No account-type movements",
    });

    const acctTbody = document.getElementById("ledger-accounts-tbody");
    acctTbody.replaceChildren();
    const accts = led.accounts || [];
    if (accts.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.textContent = "No ledger accounts found";
      tr.appendChild(td);
      acctTbody.appendChild(tr);
    } else {
      for (const a of accts.slice(0, 10)) {
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td>${escapeHtml(a.account_name)}</td>
          <td><span class="badge">${escapeHtml(a.account_type)}</span></td>
          <td class="num">${fmtMoney(a.debit_total, cur)}</td>
          <td class="num">${fmtMoney(a.credit_total, cur)}</td>
          <td class="num">${fmtMoney(a.net_credit_minus_debit, cur)}</td>
        `;
        acctTbody.appendChild(tr);
      }
    }

    // F. Reconciliation
    const rc = data.reconciliation || {};
    document.getElementById("rec-total-runs").textContent = fmtInt(rc.total_runs);
    document.getElementById("rec-matched").textContent = fmtInt(rc.matched_runs);
    document.getElementById("rec-mismatched").textContent = fmtInt(rc.mismatched_runs);
    document.getElementById("rec-open-ex").textContent = fmtInt(rc.open_exceptions);
    document.getElementById("rec-discrepancy").textContent = fmtMoney(rc.total_discrepancy_amount, cur);

    const rcTs = rc.time_series || [];
    C.renderBarChart(document.getElementById("chart-recon-trend"), {
      labels: rcTs.map((d) => d.bucket),
      stacked: true,
      series: [
        { label: "Matched", values: rcTs.map((d) => d.matched), color: "#16a34a" },
        { label: "Mismatched", values: rcTs.map((d) => d.mismatched), color: "#dc2626" },
        { label: "Pending", values: rcTs.map((d) => d.pending), color: "#d97706" },
      ],
      formatValue: (v) => fmtInt(v),
      emptyMessage: "No reconciliation runs in this range",
    });

    const exTypes = rc.exceptions_by_type || [];
    C.renderHorizontalBarChart(document.getElementById("chart-recon-exceptions"), {
      items: exTypes.map((e) => ({
        label: e.exception_type,
        value: e.count,
        color: "#dc2626",
        sublabel: `Discrepancy: ${fmtMoney(e.discrepancy_amount, cur)}`,
      })),
      formatValue: (v) => `${fmtInt(v)} cases`,
      emptyMessage: "No reconciliation exceptions recorded",
    });

    const reconTbody = document.getElementById("recon-runs-tbody");
    if (reconTbody) {
      reconTbody.replaceChildren();
      const runs = rc.recent_runs || [];
      if (runs.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 7;
        td.textContent = "No reconciliation runs recorded in this period.";
        tr.appendChild(td);
        reconTbody.appendChild(tr);
      } else {
        for (const r of runs) {
          const tr = document.createElement("tr");
          const stCls = String(r.reconciliation_status || "").toLowerCase();
          tr.innerHTML = `
            <td>#${escapeHtml(r.reconciliation_id)}</td>
            <td>Batch #${escapeHtml(r.settlement_id)}</td>
            <td class="num">${fmtMoney(r.expected_amount, cur)}</td>
            <td class="num">${fmtMoney(r.actual_amount, cur)}</td>
            <td class="num">${fmtMoney(r.difference_amount, cur)}</td>
            <td><span class="badge badge-${escapeHtml(stCls)}">${escapeHtml(r.reconciliation_status)}</span></td>
            <td>${fmtDate(r.executed_at)}</td>
          `;
          reconTbody.appendChild(tr);
        }
      }
    }

    // H. Operations (Outbox / Inbox / Webhooks)
    const ops = data.operations || {};
    C.renderDonutChart(document.getElementById("chart-outbox-status"), {
      centerLabel: "Outbox",
      size: 165,
      thickness: 24,
      segments: Object.entries(ops.outbox?.counts_by_status || {}).map(([st, cnt]) => ({
        label: st, value: cnt, color: STATUS_COLORS[st] || "#64748b",
      })),
      emptyMessage: "No outbox events",
    });
    C.renderDonutChart(document.getElementById("chart-webhook-status"), {
      centerLabel: "Webhooks",
      size: 165,
      thickness: 24,
      segments: Object.entries(ops.webhooks?.counts_by_status || {}).map(([st, cnt]) => ({
        label: st, value: cnt, color: STATUS_COLORS[st] || "#64748b",
      })),
      emptyMessage:
        ops.webhooks?.available === false
          ? "No event data available — provider_webhook_receipts table is not migrated in this database"
          : "No event data available",
    });
    const evTypes = (ops.outbox?.top_event_types || []).slice(0, 6);
    C.renderHorizontalBarChart(document.getElementById("chart-event-types"), {
      items: evTypes.map((e) => ({ label: e.event_type, value: e.count, color: "#0d9488" })),
      formatValue: (v) => fmtInt(v),
      emptyMessage: "No event types recorded",
    });
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function hasAnyData(data) {
    return (
      (data.kpis?.total_transactions || 0) > 0 ||
      (data.refunds?.total_count || 0) > 0 ||
      (data.settlements?.total_count || 0) > 0 ||
      (data.reconciliation?.total_runs || 0) > 0 ||
      (data.operations?.outbox?.total || 0) > 0
    );
  }

  async function loadDashboardAnalytics({ silent = false } = {}) {
    const reqId = ++analyticsRequestId;
    if (startDateInput.value && endDateInput.value && startDateInput.value > endDateInput.value) {
      if (silent) {
        setRefreshStatus("Refresh skipped: invalid date range", "error");
        return;
      }
      setStatus("Start date must be on or before end date.", "error");
      return;
    }
    const qs = buildFilterParams().toString();
    if (!silent) {
      applyBtn.disabled = true;
      resetBtn.disabled = true;
      setStatus("Loading analytics…", "loading");
    }
    try {
      const resp = await fetch(`/analytics/dashboard${qs ? `?${qs}` : ""}`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (reqId !== analyticsRequestId) return;
      if (silent && resp.status === 401) {
        window.location.replace("/signin?next=%2Fdashboard");
        return;
      }
      const payload = await resp.json().catch(() => null);
      if (!resp.ok) {
        throw new Error(payload?.detail || `Analytics failed (HTTP ${resp.status})`);
      }
      currentDashboardData = payload;
      renderDashboard(payload);
      if (hasAnyData(payload)) {
        dashboardContent.hidden = false;
        emptyState.hidden = true;
        if (!silent) setStatus("");
      } else {
        dashboardContent.hidden = true;
        emptyState.hidden = false;
        if (!silent) setStatus("");
      }
      const ts = new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      if (lastUpdatedEl) lastUpdatedEl.textContent = `Updated ${ts}`;
      setRefreshStatus(silent ? `Updated ${ts}` : "Live 15s");
    } catch (err) {
      if (reqId !== analyticsRequestId) return;
      if (silent) {
        setRefreshStatus(err instanceof Error ? `Refresh failed` : "Refresh failed", "error");
      } else {
        dashboardContent.hidden = true;
        emptyState.hidden = true;
        setStatus(err instanceof Error ? err.message : "Unable to load analytics.", "error");
      }
    } finally {
      if (!silent && reqId === analyticsRequestId) {
        applyBtn.disabled = false;
        resetBtn.disabled = false;
      }
    }
  }

  // ---- Fraud Models & On-Demand Risk Summary ----
  async function loadFraudModels() {
    try {
      const resp = await fetch("/analytics/fraud/models", { cache: "no-store" });
      if (!resp.ok) return;
      const data = await resp.json();
      const models = data.models || [];
      document.getElementById("fr-model-count").textContent = fmtInt(models.length);
      const dl = document.getElementById("fraud-model-datalist");
      dl.replaceChildren();
      for (const m of models) {
        const opt = document.createElement("option");
        opt.value = m.model_version;
        opt.label = `${m.model_name} (${m.model_version})`;
        dl.appendChild(opt);
      }
      const verInput = document.getElementById("fraud-model-version");
      if (models.length > 0 && !verInput.value) {
        verInput.value = models[0].model_version;
      }
    } catch {
      // Non-fatal
    }
  }

  async function loadFraudSummary() {
    const statusEl = document.getElementById("fraud-summary-status");
    const btn = document.getElementById("fraud-refresh-summary");
    const sampleSize = document.getElementById("fraud-sample-size").value || "30";
    const p = buildFilterParams();
    p.set("sample_size", sampleSize);
    btn.disabled = true;
    statusEl.className = "status-banner is-loading";
    statusEl.textContent = `Running on-demand rule-based risk scan across latest ${sampleSize} transactions…`;
    try {
      const resp = await fetch(`/analytics/fraud/summary?${p.toString()}`, { cache: "no-store" });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) throw new Error(data?.detail || `Fraud summary failed (HTTP ${resp.status})`);
      document.getElementById("fr-scanned").textContent = fmtInt(data.sample_size);
      document.getElementById("fr-high").textContent = fmtInt(data.high_risk_count);
      document.getElementById("fr-low").textContent = fmtInt(data.risk_levels?.LOW || 0);
      document.getElementById("fr-medium").textContent = fmtInt(data.risk_levels?.MEDIUM || 0);

      C.renderBarChart(document.getElementById("chart-fraud-scores"), {
        labels: (data.score_distribution || []).map((b) => b.label),
        series: [{ label: "Transactions", values: (data.score_distribution || []).map((b) => b.count), color: "#ea580c" }],
        formatValue: (v) => fmtInt(v),
        showLegend: false,
        emptyMessage: "No transactions scanned for risk scoring",
      });
      C.renderDonutChart(document.getElementById("chart-fraud-levels"), {
        centerLabel: "Scanned",
        segments: ["LOW", "MEDIUM", "HIGH", "CRITICAL"].map((lvl) => ({
          label: lvl, value: data.risk_levels?.[lvl] || 0, color: STATUS_COLORS[lvl],
        })),
        emptyMessage: "No risk-level results",
      });
      C.renderHorizontalBarChart(document.getElementById("chart-fraud-features"), {
        items: (data.feature_contributions || []).map((f) => ({
          label: f.label,
          value: f.avg_points,
          maxValue: Math.max(1, f.max_points),
          color: f.avg_points > 0 ? "#ea580c" : "#94a3b8",
          sublabel: `Avg ${f.avg_points} / ${f.max_points} max points`,
        })),
        formatValue: (v) => `${Number(v).toFixed(2)} pts`,
        emptyMessage: "No feature contribution data",
      });
      const fTs = data.trend_series || [];
      C.renderLineAreaChart(document.getElementById("chart-fraud-trend"), {
        labels: fTs.map((t) => t.bucket),
        series: [{ label: "Avg Risk Score", values: fTs.map((t) => t.avg_risk_score), color: "#dc2626" }],
        formatValue: (v) => `${Number(v).toFixed(1)} / 100`,
        showLegend: false,
        emptyMessage: "No daily risk trend available",
      });

      const fraudTbody = document.getElementById("fraud-top-tbody");
      if (fraudTbody) {
        fraudTbody.replaceChildren();
        const topTx = data.top_risk_transactions || [];
        if (topTx.length === 0) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 7;
          td.textContent = "No scanned transactions available.";
          tr.appendChild(td);
          fraudTbody.appendChild(tr);
        } else {
          for (const tx of topTx) {
            const tr = document.createElement("tr");
            const payCls = String(tx.transaction_status || "").toLowerCase();
            const riskCls = String(tx.risk_level || "low").toLowerCase();
            const signal = (tx.top_reasons && tx.top_reasons.length > 0)
              ? tx.top_reasons.join(" · ")
              : "No risk threshold triggered";
            tr.innerHTML = `
              <td>#${escapeHtml(tx.transaction_id)}</td>
              <td class="num">${fmtMoney(tx.amount, tx.currency || "INR")}</td>
              <td><span class="badge badge-${escapeHtml(payCls)}">${escapeHtml(tx.transaction_status)}</span></td>
              <td class="num"><strong>${escapeHtml(tx.risk_score)}</strong> / 100</td>
              <td><span class="risk-badge risk-badge-${escapeHtml(riskCls)}">${escapeHtml(tx.risk_level)}</span></td>
              <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(signal)}</td>
              <td><button type="button" class="button button-secondary" data-inspect-tx="${escapeHtml(tx.transaction_id)}">Inspect</button></td>
            `;
            const inspectBtn = tr.querySelector("[data-inspect-tx]");
            inspectBtn?.addEventListener("click", () => {
              fraudTxInput.value = String(tx.transaction_id);
              fraudForm?.scrollIntoView({ behavior: "smooth", block: "center" });
              if (fraudVerInput.value.trim()) {
                fraudForm?.dispatchEvent(new Event("submit", { cancelable: true }));
              } else {
                fraudVerInput.focus();
              }
            });
            fraudTbody.appendChild(tr);
          }
        }
      }
      statusEl.className = "status-banner";
      statusEl.textContent = `Scanned ${fmtInt(data.sample_size)} of ${fmtInt(data.total_matching_transactions)} matching transactions.`;
    } catch (err) {
      statusEl.className = "status-banner is-error";
      statusEl.textContent = err instanceof Error ? err.message : "Unable to load fraud summary.";
    } finally {
      btn.disabled = false;
    }
  }

  // ---- Single-Transaction Inspector ----
  const fraudForm = document.getElementById("fraud-predict-form");
  const fraudTxInput = document.getElementById("fraud-transaction-id");
  const fraudVerInput = document.getElementById("fraud-model-version");
  const fraudStatus = document.getElementById("fraud-predict-status");
  const fraudResult = document.getElementById("fraud-result");

  if (fraudForm) {
    fraudForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const txId = Number(fraudTxInput.value.trim());
      const ver = fraudVerInput.value.trim();
      if (!Number.isSafeInteger(txId) || txId <= 0) {
        fraudStatus.className = "fraud-status is-error";
        fraudStatus.textContent = "Enter a valid positive integer Transaction ID.";
        return;
      }
      if (!ver) {
        fraudStatus.className = "fraud-status is-error";
        fraudStatus.textContent = "Enter a Model version (e.g. 1.0.0).";
        return;
      }
      fraudStatus.className = "fraud-status is-loading";
      fraudStatus.textContent = "Running ML prediction & rule-based explanation…";
      fraudResult.hidden = true;
      try {
        const [mlResp, riskResp] = await Promise.all([
          fetch(`/analytics/fraud/predictions/${txId}?model_version=${encodeURIComponent(ver)}`, { cache: "no-store" }),
          fetch(`/analytics/fraud/risk/${txId}`, { cache: "no-store" }),
        ]);
        const mlData = await mlResp.json().catch(() => null);
        if (!mlResp.ok) throw new Error(mlData?.detail || `Prediction failed (HTTP ${mlResp.status})`);

        const prob = Number(mlData.fraud_probability);
        const cat = String(mlData.risk_category || "LOW");
        C.renderGauge(document.getElementById("chart-fraud-gauge"), {
          value: prob * 100,
          max: 100,
          label: `ML Score · ${cat}`,
          displayValue: `${(prob * 100).toFixed(1)}%`,
          color: STATUS_COLORS[cat] || "#0d9488",
        });
        document.getElementById("fraud-probability").textContent = `${(prob * 100).toFixed(2)}% (${prob.toFixed(4)})`;
        document.getElementById("fraud-predicted-class").textContent = mlData.predicted_class === 1 ? "1 (Flagged)" : "0 (Not flagged)";
        const catBadge = document.getElementById("fraud-risk-category");
        catBadge.textContent = cat;
        catBadge.className = `risk-badge risk-badge-${cat.toLowerCase()}`;
        document.getElementById("fraud-result-model-version").textContent = mlData.model_version || "—";
        document.getElementById("fraud-result-model-name").textContent = mlData.model_name || "—";
        document.getElementById("fraud-prediction-timestamp").textContent = fmtDate(mlData.prediction_timestamp);
        document.getElementById("fraud-result-disclaimer").textContent = mlData.disclaimer || "";

        const ruleBox = document.getElementById("fraud-rule-breakdown");
        if (riskResp.ok) {
          const riskData = await riskResp.json();
          ruleBox.hidden = false;
          C.renderHorizontalBarChart(document.getElementById("chart-fraud-single-features"), {
            items: Object.entries(riskData.feature_contributions || {}).map(([name, val]) => ({
              label: name.replaceAll("_", " ").replace(/\b\w/g, (c) => c.toUpperCase()),
              value: val.points,
              maxValue: val.maximum_points,
              color: val.points > 0 ? "#ea580c" : "#94a3b8",
            })),
            formatValue: (v, it) => `${v} / ${it.maxValue} pts`,
          });
          const reasonsList = document.getElementById("fraud-reasons-list");
          reasonsList.replaceChildren();
          const reasons = riskData.reasons || [];
          if (reasons.length === 0) {
            const li = document.createElement("li");
            li.textContent = `Rule-based score: ${riskData.risk_score}/100 (${riskData.risk_level}) — no risk threshold triggered.`;
            reasonsList.appendChild(li);
          } else {
            reasons.forEach((r) => {
              const li = document.createElement("li");
              li.textContent = r;
              reasonsList.appendChild(li);
            });
          }
        } else {
          ruleBox.hidden = true;
        }
        fraudResult.hidden = false;
        fraudStatus.className = "fraud-status";
        fraudStatus.textContent = `Loaded fraud insights for Transaction #${txId}.`;
      } catch (err) {
        fraudStatus.className = "fraud-status is-error";
        fraudStatus.textContent = err instanceof Error ? err.message : "Prediction failed.";
      }
    });
  }

  document.getElementById("fraud-reset-button")?.addEventListener("click", () => {
    fraudTxInput.value = "";
    fraudResult.hidden = true;
    fraudStatus.className = "fraud-status";
    fraudStatus.textContent = "Enter a transaction ID and model version, then click Inspect & Predict.";
  });

  document.getElementById("fraud-refresh-summary")?.addEventListener("click", loadFraudSummary);

  // ---- Data Explorer ----
  const ENTITY_COLS = {
    payments: [
      ["transaction_id", "ID"], ["merchant_name", "Merchant"], ["amount", "Amount", "money"],
      ["status", "Status", "badge"], ["idempotency_key", "Idempotency Key"], ["created_at", "Created", "date"],
    ],
    refunds: [
      ["refund_id", "Refund ID"], ["transaction_id", "Tx ID"], ["refund_reference", "Reference"],
      ["amount", "Amount", "money"], ["status", "Status", "badge"], ["created_at", "Created", "date"],
    ],
    settlements: [
      ["settlement_id", "Batch ID"], ["settlement_reference", "Reference"], ["merchant_name", "Merchant"],
      ["gross_amount", "Gross", "money"], ["adjustment_amount", "Adj", "money"],
      ["net_amount", "Net", "money"], ["status", "Status", "badge"], ["created_at", "Created", "date"],
    ],
    reconciliation_exceptions: [
      ["exception_id", "ID"], ["reconciliation_id", "Run ID"], ["exception_type", "Type"],
      ["discrepancy_amount", "Discrepancy", "money"], ["status", "Status", "badge"], ["created_at", "Created", "date"],
    ],
    ledger_transactions: [
      ["ledger_transaction_id", "ID"], ["posting_type", "Posting", "badge"], ["posting_reference", "Reference"],
      ["entry_count", "Entries"], ["posted_at", "Posted At", "date"],
    ],
    outbox_events: [
      ["outbox_event_id", "ID"], ["event_type", "Event"], ["aggregate_type", "Aggregate"],
      ["aggregate_id", "Agg ID"], ["status", "Status", "badge"], ["retry_count", "Retries"], ["created_at", "Created", "date"],
    ],
    webhook_receipts: [
      ["receipt_id", "ID"], ["provider", "Provider"], ["event_type", "Event"],
      ["provider_event_id", "Event ID"], ["status", "Status", "badge"], ["received_at", "Received", "date"],
    ],
  };

  async function loadExplorerRecords() {
    const statusEl = document.getElementById("explorer-status");
    const thead = document.getElementById("explorer-thead");
    const tbody = document.getElementById("explorer-tbody");
    const p = buildFilterParams();
    p.set("entity", explorerState.entity);
    p.set("page", String(explorerState.page));
    p.set("page_size", String(explorerState.pageSize));
    if (explorerState.search) p.set("search", explorerState.search);
    if (explorerState.entity !== "payments") p.delete("status");

    statusEl.textContent = "Loading records…";
    try {
      const resp = await fetch(`/analytics/records?${p.toString()}`, { cache: "no-store" });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) throw new Error(data?.detail || `Failed to load records (HTTP ${resp.status})`);
      const cols = ENTITY_COLS[explorerState.entity] || [];
      thead.innerHTML = `<tr>${cols.map((c) => `<th class="${c[2] === "money" ? "num" : ""}">${c[1]}</th>`).join("")}</tr>`;
      tbody.replaceChildren();
      const items = data.items || [];
      if (items.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = cols.length;
        td.textContent = "No matching records found.";
        tr.appendChild(td);
        tbody.appendChild(tr);
      } else {
        for (const row of items) {
          const tr = document.createElement("tr");
          tr.innerHTML = cols.map(([key, , kind]) => {
            const val = row[key];
            if (kind === "money") return `<td class="num">${fmtMoney(val, row.currency || "INR")}</td>`;
            if (kind === "badge") {
              const cls = String(val || "").toLowerCase();
              return `<td><span class="badge badge-${escapeHtml(cls)}">${escapeHtml(val ?? "—")}</span></td>`;
            }
            if (kind === "date") return `<td>${fmtDate(val)}</td>`;
            return `<td>${escapeHtml(val ?? "—")}</td>`;
          }).join("");
          tbody.appendChild(tr);
        }
      }
      explorerState.totalPages = data.total_pages || 1;
      document.getElementById("explorer-page-info").textContent =
        `Page ${data.page} of ${explorerState.totalPages} · ${fmtInt(data.total)} records`;
      document.getElementById("explorer-prev").disabled = data.page <= 1;
      document.getElementById("explorer-next").disabled = data.page >= explorerState.totalPages;
      statusEl.textContent = "";
    } catch (err) {
      statusEl.className = "status-banner is-error";
      statusEl.textContent = err instanceof Error ? err.message : "Failed to load records.";
    }
  }

  function jumpToExplorer(entity, optionalStatus = "") {
    explorerState.entity = entity;
    explorerState.page = 1;
    if (optionalStatus && entity === "payments") statusFilter.value = optionalStatus;
    document.querySelectorAll(".tab-btn").forEach((b) =>
      b.classList.toggle("is-active", b.dataset.entity === entity)
    );
    document.getElementById("explorer-section")?.scrollIntoView({ behavior: "smooth" });
    loadExplorerRecords();
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      explorerState.entity = btn.dataset.entity;
      explorerState.page = 1;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("is-active", b === btn));
      loadExplorerRecords();
    });
  });

  document.getElementById("explorer-search-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    explorerState.search = document.getElementById("explorer-search-input").value.trim();
    explorerState.page = 1;
    loadExplorerRecords();
  });

  document.getElementById("explorer-prev")?.addEventListener("click", () => {
    if (explorerState.page > 1) { explorerState.page--; loadExplorerRecords(); }
  });
  document.getElementById("explorer-next")?.addEventListener("click", () => {
    if (explorerState.page < explorerState.totalPages) { explorerState.page++; loadExplorerRecords(); }
  });

  document.querySelectorAll("[data-jump-explorer]").forEach((btn) => {
    btn.addEventListener("click", () => jumpToExplorer(btn.dataset.jumpExplorer));
  });
  document.querySelectorAll(".kpi-card[data-explore]").forEach((card) => {
    card.addEventListener("click", () => jumpToExplorer(card.dataset.explore, card.dataset.status || ""));
  });

  // ---- Date Presets & Global Filters ----
  function toIsoDate(d) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  document.querySelectorAll(".pill-button[data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".pill-button").forEach((b) => b.classList.toggle("is-active", b === btn));
      const preset = btn.dataset.preset;
      const now = new Date();
      if (preset === "all") {
        startDateInput.value = "";
        endDateInput.value = "";
      } else if (preset === "today") {
        const s = toIsoDate(now);
        startDateInput.value = s;
        endDateInput.value = s;
      } else if (preset === "6m") {
        startDateInput.value = toIsoDate(subtractMonthsClamped(now, 6));
        endDateInput.value = toIsoDate(now);
      } else {
        const days = preset === "7d" ? 6 : preset === "30d" ? 29 : 89;
        const from = new Date(now);
        from.setDate(from.getDate() - days);
        startDateInput.value = toIsoDate(from);
        endDateInput.value = toIsoDate(now);
      }
      loadAll();
    });
  });

  function loadAll() {
    loadDashboardAnalytics();
    loadExplorerRecords();
    loadFraudSummary();
  }

  filterForm.addEventListener("submit", (e) => {
    e.preventDefault();
    document.querySelectorAll(".pill-button").forEach((b) => b.classList.remove("is-active"));
    loadAll();
  });

  resetBtn.addEventListener("click", () => {
    startDateInput.value = "";
    endDateInput.value = "";
    statusFilter.value = "";
    merchantFilter.value = "";
    granularitySelect.value = "day";
    document.querySelectorAll(".pill-button").forEach((b) =>
      b.classList.toggle("is-active", b.dataset.preset === "all")
    );
    loadAll();
  });

  refreshBtn?.addEventListener("click", loadAll);
  exportBtn?.addEventListener("click", downloadReport);

  let analyticsRefreshTimer = null;
  function startAnalyticsPolling() {
    if (analyticsRefreshTimer !== null) return;
    analyticsRefreshTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        loadDashboardAnalytics({ silent: true });
      }
    }, 15000);
  }

  // ---- Sidebar Active Highlight ----
  const navLinks = Array.from(document.querySelectorAll("#sidebar-nav a"));
  navLinks.forEach((link) => {
    link.addEventListener("click", () => {
      navLinks.forEach((l) => l.classList.toggle("is-active", l === link));
    });
  });

  // ---- Auth & Bootstrap ----
  signOutButton?.addEventListener("click", async () => {
    signOutButton.disabled = true;
    try {
      const resp = await fetch("/auth/logout", {
        method: "POST", credentials: "same-origin", headers: { Accept: "application/json" }, cache: "no-store",
      });
      if (!resp.ok) throw new Error(`Sign-out failed (HTTP ${resp.status}).`);
      window.location.replace("/signin");
    } catch (err) {
      signOutButton.disabled = false;
      setStatus(err instanceof Error ? err.message : "Unable to sign out.", "error");
    }
  });

  async function init() {
    if (!dashboardAuthEnabled) {
      sessionUsername.textContent = "Local demo mode";
      signOutButton.hidden = true;
      loadFraudModels();
      loadAll();
      startAnalyticsPolling();
      return;
    }
    setStatus("Checking sign-in session…", "loading");
    try {
      const resp = await fetch("/auth/session", { credentials: "same-origin", cache: "no-store" });
      if (resp.status === 401) {
        window.location.replace("/signin?next=%2Fdashboard");
        return;
      }
      if (!resp.ok) throw new Error(`Session check failed (HTTP ${resp.status}).`);
      const session = await resp.json();
      if (session?.authenticated !== true) {
        window.location.replace("/signin?next=%2Fdashboard");
        return;
      }
      sessionUsername.textContent = session.username;
      loadFraudModels();
      loadAll();
      startAnalyticsPolling();
    } catch (err) {
      setStatus(err instanceof Error ? err.message : "Unable to verify session.", "error");
    }
  }

  init();
})();
