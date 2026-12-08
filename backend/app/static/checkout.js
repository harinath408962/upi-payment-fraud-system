const checkoutForm = document.getElementById("checkout-form");
const merchantInput = document.getElementById("checkout-merchant");
const customerInput = document.getElementById("checkout-customer");
const methodInput = document.getElementById("checkout-method");
const amountInput = document.getElementById("checkout-amount");
const outcomeInput = document.getElementById("checkout-outcome");
const submitButton = document.getElementById("checkout-submit");
const optionsStatus = document.getElementById("checkout-options-status");
const receipt = document.getElementById("checkout-receipt");
const receiptStatus = document.getElementById("receipt-status");
const receiptExplanation = document.getElementById("receipt-explanation");
const pendingConfirmation = document.getElementById("pending-confirmation");
const replayButton = document.getElementById("replay-payment");
const newPaymentButton = document.getElementById("new-payment");
const copyKeyButton = document.getElementById("copy-idempotency-key");
const STORAGE_KEY = "upi-demo-payment-intent";

let customerOptions = [];
let currentIntent = null;
let currentPayment = null;
let busy = false;

function setOptionsStatus(message, state = "") {
  optionsStatus.textContent = message;
  optionsStatus.className = `checkout-message${state ? ` is-${state}` : ""}`;
}

function setBusy(nextBusy) {
  busy = nextBusy;
  submitButton.disabled = nextBusy || merchantInput.disabled;
  replayButton.disabled = nextBusy;
  newPaymentButton.disabled = nextBusy;
  copyKeyButton.disabled = nextBusy;
  document.getElementById("confirm-success").disabled = nextBusy;
  document.getElementById("confirm-failure").disabled = nextBusy;
  submitButton.querySelector("span").textContent = nextBusy
    ? "Processing…"
    : "Simulate payment";
}

function createIdempotencyKey() {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function populateSelect(element, items, valueField, labelFactory, placeholder) {
  element.replaceChildren();
  const placeholderOption = document.createElement("option");
  placeholderOption.value = "";
  placeholderOption.textContent = placeholder;
  element.append(placeholderOption);
  for (const item of items) {
    const option = document.createElement("option");
    option.value = String(item[valueField]);
    option.textContent = labelFactory(item);
    element.append(option);
  }
}

function methodsForCustomer(customerId) {
  const customer = customerOptions.find(
    (item) => String(item.customer_id) === String(customerId),
  );
  return customer?.payment_methods ?? [];
}

function updatePaymentMethods(selectedMethodId = "") {
  const methods = methodsForCustomer(customerInput.value);
  populateSelect(
    methodInput,
    methods,
    "payment_method_id",
    (method) =>
      `${method.method_type}${method.display_identifier ? ` · ${method.display_identifier}` : ""}`,
    methods.length ? "Choose a payment method" : "No active methods",
  );
  if (selectedMethodId) {
    methodInput.value = String(selectedMethodId);
  }
  methodInput.disabled = methods.length === 0;
  submitButton.disabled = methods.length === 0 || busy;
}

function saveIntent() {
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        intent: currentIntent,
        payment: currentPayment,
      }),
    );
    return true;
  } catch {
    setOptionsStatus(
      "Your browser could not save the retry key. Keep this page open while testing retries.",
      "error",
    );
    return false;
  }
}

function restoreIntent() {
  let saved;
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return;
    saved = JSON.parse(raw);
  } catch {
    sessionStorage.removeItem(STORAGE_KEY);
    setOptionsStatus(
      "A saved demo attempt could not be restored. Start a new payment.",
      "error",
    );
    return;
  }

  if (
    !saved ||
    typeof saved.intent?.key !== "string" ||
    !saved.intent.body ||
    typeof saved.intent.fingerprint !== "string"
  ) {
    sessionStorage.removeItem(STORAGE_KEY);
    return;
  }

  currentIntent = saved.intent;
  currentPayment = saved.payment ?? null;
  merchantInput.value = String(currentIntent.body.merchant_id);
  customerInput.value = String(currentIntent.body.customer_id);
  updatePaymentMethods(currentIntent.body.payment_method_id);
  amountInput.value = currentIntent.body.amount;
  if (currentPayment) {
    renderPayment(currentPayment, "Restored this browser session’s payment.");
  } else {
    setOptionsStatus(
      "A payment may already have been submitted. Retry with the saved key to safely check it.",
      "loading",
    );
  }
}

async function readJsonResponse(response) {
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error(`The service returned an invalid response (HTTP ${response.status}).`);
  }
  if (!response.ok) {
    const detail =
      typeof payload?.detail === "string" ? payload.detail : "";
    throw new Error(detail || `Request failed (HTTP ${response.status}).`);
  }
  return payload;
}

function renderPayment(payment, explanation) {
  currentPayment = payment;
  document.getElementById("receipt-transaction-id").textContent =
    String(payment.transaction_id);
  document.getElementById("receipt-amount").textContent =
    `INR ${Number(payment.amount).toFixed(2)}`;
  document.getElementById("receipt-idempotency-key").textContent =
    currentIntent.key;

  const status = String(payment.transaction_status || "UNKNOWN").toUpperCase();
  receiptStatus.textContent = status;
  receiptStatus.className = `receipt-status receipt-status-${status.toLowerCase()}`;
  receiptExplanation.textContent = explanation;
  pendingConfirmation.hidden = status !== "PENDING";
  receipt.hidden = false;
  saveIntent();
}

function paymentBodyFromForm() {
  const amount = Number(amountInput.value);
  if (!Number.isFinite(amount) || amount <= 0 || amount > 9999999.99) {
    throw new Error("Enter a valid payment amount.");
  }
  if (!merchantInput.value || !customerInput.value || !methodInput.value) {
    throw new Error("Choose a merchant, demo payer, and active payment method.");
  }
  return {
    merchant_id: Number(merchantInput.value),
    customer_id: Number(customerInput.value),
    payment_method_id: Number(methodInput.value),
    amount: amount.toFixed(2),
    currency: "INR",
  };
}

async function createOrReplayPayment({ replayOnly = false } = {}) {
  if (busy) return;

  let body;
  try {
    body = currentIntent && replayOnly
      ? currentIntent.body
      : paymentBodyFromForm();
  } catch (error) {
    setOptionsStatus(
      error instanceof Error ? error.message : "Check the payment details.",
      "error",
    );
    return;
  }

  const fingerprint = JSON.stringify(body);
  if (!currentIntent || currentIntent.fingerprint !== fingerprint) {
    currentIntent = {
      key: createIdempotencyKey(),
      body,
      fingerprint,
    };
    currentPayment = null;
  }
  saveIntent();
  setBusy(true);
  setOptionsStatus("Submitting payment request…", "loading");

  try {
    const createResponse = await fetch("/payments/", {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "Idempotency-Key": currentIntent.key,
      },
      body: JSON.stringify(currentIntent.body),
      cache: "no-store",
    });
    const payment = await readJsonResponse(createResponse);

    if (replayOnly) {
      renderPayment(
        payment,
        `Replay returned transaction ${payment.transaction_id}; no second payment was created.`,
      );
      setOptionsStatus("Same request replayed with its original idempotency key.", "success");
      return;
    }

    renderPayment(
      payment,
      "Payment request recorded. Waiting for the simulated provider response.",
    );
    if (
      payment.transaction_status === "CREATED" ||
      payment.transaction_status === "FAILED"
    ) {
      setOptionsStatus("Simulating the provider response…", "loading");
      const processResponse = await fetch(
        `/payments/${encodeURIComponent(String(payment.transaction_id))}/process`,
        {
          method: "POST",
          headers: {
            Accept: "application/json",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ outcome: outcomeInput.value }),
          cache: "no-store",
        },
      );
      const processedPayment = await readJsonResponse(processResponse);
      renderPayment(
        processedPayment,
        outcomeInput.value === "SUCCESS"
          ? "Provider simulation succeeded. A balanced payment posting was created."
          : outcomeInput.value === "FAILED"
            ? "Provider simulation declined the payment. No successful-payment posting was created."
            : "Provider response is pending. No successful-payment posting exists until confirmation.",
      );
    } else {
      renderPayment(
        payment,
        "This idempotency key already belongs to this transaction; the existing state was returned.",
      );
    }
    setOptionsStatus("Payment state saved. Dashboard analytics refresh automatically.", "success");
  } catch (error) {
    setOptionsStatus(
      error instanceof Error
        ? `${error.message} Retry this exact request to reuse its saved key.`
        : "Payment request failed. Retry this exact request to reuse its saved key.",
      "error",
    );
  } finally {
    setBusy(false);
  }
}

async function confirmPayment(outcome) {
  if (!currentPayment || busy) return;
  setBusy(true);
  setOptionsStatus("Applying provider confirmation…", "loading");
  try {
    const response = await fetch(
      `/payments/${encodeURIComponent(String(currentPayment.transaction_id))}/confirm`,
      {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ outcome }),
        cache: "no-store",
      },
    );
    const payment = await readJsonResponse(response);
    renderPayment(
      payment,
      outcome === "SUCCESS"
        ? "The pending payment was confirmed successfully and posted to the ledger."
        : "The pending payment was confirmed as failed.",
    );
    setOptionsStatus("Provider confirmation saved.", "success");
  } catch (error) {
    setOptionsStatus(
      error instanceof Error ? error.message : "Unable to confirm this payment.",
      "error",
    );
  } finally {
    setBusy(false);
  }
}

async function loadOptions() {
  setOptionsStatus("Loading local demo records…", "loading");
  try {
    const response = await fetch("/payments/demo/options", {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    const options = await readJsonResponse(response);
    customerOptions = Array.isArray(options.customers) ? options.customers : [];
    populateSelect(
      merchantInput,
      Array.isArray(options.merchants) ? options.merchants : [],
      "merchant_id",
      (merchant) => merchant.merchant_name,
      "Choose a demo merchant",
    );
    populateSelect(
      customerInput,
      customerOptions,
      "customer_id",
      (customer) => customer.customer_name,
      "Choose a demo payer",
    );

    const hasOptions =
      merchantInput.options.length > 1 && customerInput.options.length > 1;
    merchantInput.disabled = !hasOptions;
    customerInput.disabled = !hasOptions;
    if (hasOptions) {
      customerInput.value = customerInput.options[1].value;
      updatePaymentMethods();
      setOptionsStatus("Demo records loaded. This simulator does not move real money.");
      restoreIntent();
    } else {
      methodInput.disabled = true;
      submitButton.disabled = true;
      setOptionsStatus(
        "No active demo merchants or payment methods found. Run the synthetic payment history command first.",
        "error",
      );
    }
  } catch (error) {
    merchantInput.disabled = true;
    customerInput.disabled = true;
    methodInput.disabled = true;
    submitButton.disabled = true;
    setOptionsStatus(
      error instanceof Error
        ? `Unable to load payment options: ${error.message}`
        : "Unable to load demo payment options.",
      "error",
    );
  }
}

customerInput.addEventListener("change", () => updatePaymentMethods());

checkoutForm.addEventListener("submit", (event) => {
  event.preventDefault();
  createOrReplayPayment();
});

replayButton.addEventListener("click", () => {
  createOrReplayPayment({ replayOnly: true });
});

newPaymentButton.addEventListener("click", () => {
  currentIntent = null;
  currentPayment = null;
  sessionStorage.removeItem(STORAGE_KEY);
  receipt.hidden = true;
  pendingConfirmation.hidden = true;
  amountInput.value = "250.00";
  setOptionsStatus("Ready for a new payment. A fresh idempotency key will be created.");
});

document.getElementById("confirm-success").addEventListener("click", () => {
  confirmPayment("SUCCESS");
});

document.getElementById("confirm-failure").addEventListener("click", () => {
  confirmPayment("FAILED");
});

copyKeyButton.addEventListener("click", async () => {
  if (!currentIntent) return;
  try {
    await navigator.clipboard.writeText(currentIntent.key);
    setOptionsStatus("Idempotency key copied.");
  } catch {
    setOptionsStatus("Clipboard access is unavailable; select and copy the displayed key.", "error");
  }
});

loadOptions();
