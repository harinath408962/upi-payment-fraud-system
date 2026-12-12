# UPI – Razorpay Transaction and Fraud Detection System

A DBMS mini-project that simulates a UPI payment gateway and its payment lifecycle. It demonstrates payment processing, refunds, double-entry ledger posting, merchant settlement, payout reconciliation, reliable event delivery, analytics, and an analytics-only synthetic fraud model.

> **Provider and ML scope:** the provider is a local simulator; this project does not connect to Razorpay. Fraud model outputs are based on synthetic labels, are not calibrated real-world probabilities, and must never control payment authorization or financial decisions.

## Architecture

```text
Browser dashboard
       │ HTTP / JSON
       ▼
FastAPI routes ──► Pydantic schemas
       │
       ▼
Service layer ───► SQLAlchemy ───► MySQL
       │                              │
       └── writes outbox events ──────┘
                                      │
Separate outbox worker ──────────────┘

Provider webhook ─► signature and receipt checks ─► payment processing
                 └► optional raw event archive in MongoDB
```

The FastAPI application is `backend/app/main.py` (`app.main:app`). Routes handle HTTP and input/output validation, while service modules implement business rules and database operations. `backend/app/db/session.py` creates the SQLAlchemy engine and request-scoped sessions. MySQL is reached through the `mysql+pymysql` URL.

The outbox worker is a separate process. Business changes and their outbox records are committed together; the worker claims events, passes them to the inbox consumer, and records delivery or retry state. MongoDB is optional and stores raw provider webhook events; MySQL remains the relational system of record.

## Technology stack

- Python, FastAPI, Pydantic, SQLAlchemy
- MySQL 8 with PyMySQL
- Optional MongoDB with PyMongo for raw provider webhook archives
- HTML, CSS, and JavaScript dashboard served by FastAPI
- Scikit-learn, NumPy, and joblib for synthetic fraud model training and inference
- Pytest for unit and integration tests

## Main modules

| Area | Implementation |
|---|---|
| Payments and attempts | `backend/app/api/routes/payments.py`, `backend/app/services/payment_service.py`, `provider_processing_service.py`, and `provider_simulator.py` |
| Provider webhooks | `backend/app/api/routes/provider_webhooks.py` and the webhook verification, receipt, event-store, and processing services |
| Refunds and recovery | `backend/app/api/routes/refunds.py`, `refund_service.py`, `refund_posting_service.py` |
| Ledger | `ledger_account_service.py`, `ledger_posting_service.py`, `refund_posting_service.py`, and `settlement_posting_service.py` |
| Settlement and reconciliation | `settlement_service.py` and `reconciliation_service.py` |
| Outbox and inbox | `outbox_service.py`, `outbox_delivery_service.py`, `event_consumer_service.py`, and `backend/app/workers/outbox_worker.py` |
| Analytics | `backend/app/api/routes/analytics.py` and `backend/app/services/analytics_service.py` |
| Fraud features and rules | `fraud_feature_service.py` and `fraud_risk_service.py` |
| Synthetic ML | `synthetic_fraud_dataset.py`, `fraud_ml_service.py`, and `fraud_prediction_service.py` |
| Synthetic payment history | `backend/app/services/synthetic_payment_history.py` |
| Website, checkout simulator, and dashboard | `backend/app/static/landing.html`, `checkout.html`, `checkout.js`, `dashboard.html`, `dashboard.css`, and `dashboard.js` |

The fraud prediction endpoint is read-only and uses an explicitly selected persisted model version. The rule-based scoring service is separate and does not authorize, reject, or alter payments.

## Database setup

Use MySQL 8. The numbered scripts under `database/schema` describe the intended schema. They are manual SQL setup/upgrade scripts, not an application migration runner. This project does not run them at application startup.

For an initial local setup, create the application database, then apply the scripts in numeric order to that database:

1. `01_initial_schema.sql`
2. `02_financial_schema.sql`
3. `03_outbox_schema.sql`
4. `04_ledger_account_integrity.sql`
5. `05_settlement_item_unique_transaction.sql`
6. `06_refund_schema.sql`
7. `07_role3_outbox_upgrade.sql`
8. `08_role3_outbox_worker_upgrade.sql`
9. `09_role3_inbox_schema.sql`
10. `10_role3_provider_webhook_receipts.sql`
11. `11_role3_payment_attempt_reference.sql`

The scripts contain `USE upi_fraud_system`; create that database first and check the selected database before executing SQL. Scripts 04–05 and 07–08–11 include `ALTER TABLE` operations intended to upgrade the earlier schema, so do not rerun them on an already upgraded database. This README does not execute any SQL.

The SQLAlchemy table definitions are in `backend/app/models`. They describe columns and core constraints; the SQL schema scripts remain authoritative for the complete MySQL schema, including the generated ledger account scope column.

## Configuration

From PowerShell at the repository root:

```powershell
Copy-Item backend/.env.example backend/.env
```

Edit `backend/.env` locally and set `DATABASE_URL` to your MySQL connection, for example:

```dotenv
DATABASE_URL=mysql+pymysql://root:YOUR_LOCAL_PASSWORD@localhost:3306/upi_fraud_system
```

Do not commit `.env` or place real credentials in source files. The checked-in example is a placeholder. MongoDB is disabled by default. To enable webhook raw-event archiving, set `MONGODB_ENABLED=true`, `MONGODB_URL`, and `MONGODB_DATABASE`. Set `PROVIDER_WEBHOOK_SECRET` to a secret of at least 32 characters to accept signed provider webhooks.

Dashboard sign-in is enabled by default and uses one operator account configured outside the database. It adds no user table, schema change, or migration. From `backend`, create a password hash and session secret:

```powershell
python -m app.core.dashboard_auth
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

The first command prompts for a password twice and prints only its PBKDF2 hash. Put the resulting hash, an operator username, and the generated random secret in `backend/.env`:

```dotenv
DASHBOARD_USERNAME=operator
DASHBOARD_PASSWORD_HASH=paste_the_generated_hash_here
DASHBOARD_SESSION_SECRET=paste_the_generated_random_secret_here
DASHBOARD_COOKIE_SECURE=true
DASHBOARD_AUTH_ENABLED=true
```

Keep `.env` private. The dashboard session cookie is signed, `HttpOnly`, `SameSite=Strict`, and expires after eight hours. `DASHBOARD_COOKIE_SECURE=true` requires HTTPS; for local HTTP-only development, set it to `false`. With `DASHBOARD_AUTH_ENABLED=true`, the dashboard page and all `/analytics/*` endpoints require sign-in. Existing payment, refund, settlement, webhook, and worker APIs retain their current access behavior.

For a temporary local presentation, set `DASHBOARD_AUTH_ENABLED=false` in `backend/.env`. The public landing page remains at `/`, while `/dashboard` opens without sign-in and analytics endpoints use the configured database and services. The sign-in control is skipped. This mode is for local demonstration only; restore `DASHBOARD_AUTH_ENABLED=true` after the presentation. The default remains enabled.

## Install and start the backend

```powershell
cd backend
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r ..\requirements.txt
uvicorn app.main:app --reload
```

The app reads `.env` from its current working directory, so start it from `backend`. The health route checks the relational database with `SELECT 1`.

## Start the outbox worker

In a second PowerShell window, use the same environment and working directory:

```powershell
cd backend
.venv\Scripts\Activate.ps1
python -m app.workers.outbox_worker
```

The worker polls pending events and uses retry delays and processing leases. It does not require a schema migration at startup; the outbox and inbox tables must already exist.

## Dashboard

Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/) for the public project landing page. Choose **Operator sign in** to sign in and open `/dashboard`; with authentication disabled for a local presentation, `/dashboard` is available directly. The dashboard provides quick date ranges, a rolling six-month payment-volume chart, a CSV report export, and payment, refund, settlement, reconciliation, ledger, and synthetic fraud views. It loads figures from `/analytics/overview`; amounts are shown per currency and selected date ranges include both dates. Dashboard analytics refresh quietly every 15 seconds while the page is visible. Sign out is available while authentication is enabled.

With `DEBUG=true`, open [http://127.0.0.1:8000/checkout](http://127.0.0.1:8000/checkout) to run a local simulated checkout using active demo merchants and payment methods. The page can simulate success, failure, and pending/timeout outcomes; it also demonstrates replaying an identical request with the same idempotency key and confirming a pending result. The demo key is retained in the browser tab's session storage so a retry after a page refresh can reuse it. Analytics refresh on the dashboard after a payment. This is not a UPI, bank, or Razorpay integration and does not move money; never enter real credentials, UPI PINs, or OTPs. The checkout page and demo-options endpoint are disabled when `DEBUG=false`.

The ML Fraud Insights form needs an existing transaction ID and a model version that has been trained and persisted. If no model artifact exists for that version, the API returns an error and the dashboard displays it.

### Generate a synthetic payment history

From the `backend` directory, run:

```powershell
python -m app.services.synthetic_payment_history
```

By default this creates 24 INR transactions per month across the current month and the previous five months. Payments use synthetic merchants, customers, and UPI/card/wallet methods, with a mix of successful, failed, pending, and unprocessed outcomes. The generator backdates transaction, attempt, and ledger timestamps so dashboard date filters and the monthly chart show historical activity. It writes through the payment and provider-processing services, so successful payments receive normal ledger postings and outbox events.

The generator is safe to rerun: deterministic idempotency keys make it skip records it already created. Adjust the volume with `--months` (1–24), `--payments-per-month` (1–500), and `--seed`:

```powershell
python -m app.services.synthetic_payment_history --months 6 --payments-per-month 40
```

These are synthetic demonstration records, not real customer or payment data. The generator creates its own clearly labeled demo entities in the configured database. Run it only against a local/demo database, then refresh the dashboard. The outbox worker can be running during generation and will deliver the generated events.

## Demo walkthrough

These commands are for a local demo after creating the schema and configuring the app. They create demo merchant/customer/payment-method rows only when you execute the SQL. Use a fresh local database or change the demo emails and token if you repeat the setup.

1. In MySQL, insert demo entities and note the three IDs returned by the final query:

   ```sql
   USE upi_fraud_system;

   INSERT INTO merchants (merchant_name, email, phone, business_type)
   VALUES ('Demo Merchant', 'demo-merchant-001@example.test', '9000000001', 'Retail');
   SET @merchant_id = LAST_INSERT_ID();

   INSERT INTO customers (customer_name, email, phone)
   VALUES ('Demo Customer', 'demo-customer-001@example.test', '9000000002');
   SET @customer_id = LAST_INSERT_ID();

   INSERT INTO payment_methods (customer_id, method_type, payment_token, display_identifier)
   VALUES (@customer_id, 'UPI', 'demo-payment-token-001', 'demo@upi');
   SET @payment_method_id = LAST_INSERT_ID();

   SELECT @merchant_id AS merchant_id,
          @customer_id AS customer_id,
          @payment_method_id AS payment_method_id;
   ```

2. Choose a dashboard mode. For the normal sign-in flow, configure operator credentials and leave `DASHBOARD_AUTH_ENABLED=true`. For a local presentation only, set `DASHBOARD_AUTH_ENABLED=false`; no operator credentials are needed. Start the API and outbox worker in separate terminals, then open `/signin` and sign in, or open `/` directly in local demo mode. Verify `/health` reports a connected database.
3. From PowerShell, create a simulated successful payment. Replace the IDs with the values from step 1:

   ```powershell
   $merchantId = 1
   $customerId = 1
   $paymentMethodId = 1
   $payment = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/payments/' -Method Post -Headers @{'Idempotency-Key'='demo-payment-001'} -ContentType 'application/json' -Body (@{merchant_id=$merchantId; customer_id=$customerId; payment_method_id=$paymentMethodId; amount='100.00'} | ConvertTo-Json)
   $transactionId = $payment.transaction_id
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/payments/$transactionId/process" -Method Post -ContentType 'application/json' -Body (@{outcome='SUCCESS'} | ConvertTo-Json)
   ```

   The returned transaction ID is useful for the refund and fraud prediction steps. A successful simulated payment also creates its ledger posting.
4. Optionally simulate a refund, then refresh the analytics dashboard:

   ```powershell
   $refund = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/refunds/' -Method Post -Headers @{'Idempotency-Key'='demo-refund-001'} -ContentType 'application/json' -Body (@{transaction_id=$transactionId; amount='25.00'; outcome='SUCCESS'} | ConvertTo-Json)
   ```

   This simulator outcome completes the refund immediately and records its ledger posting. For a pending flow, use `outcome='TIMEOUT'`, then call `/refunds/{refund_id}/confirm` with `{"outcome":"SUCCESS"}`.
5. Create and complete a settlement, then reconcile it using the returned net amount:

   ```powershell
   $settlement = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/settlements/' -Method Post -ContentType 'application/json' -Body (@{merchant_id=$merchantId} | ConvertTo-Json)
   $settlementId = $settlement.settlement_id
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/settlements/$settlementId/process" -Method Post
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/settlements/$settlementId/confirm" -Method Post -ContentType 'application/json' -Body (@{outcome='SUCCESS'} | ConvertTo-Json)
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/settlements/$settlementId/reconcile" -Method Post -ContentType 'application/json' -Body (@{actual_amount=$settlement.net_amount} | ConvertTo-Json)
   ```

6. In the `backend` terminal, train and persist the synthetic model using the command below. Enter the printed model version and the payment transaction ID in ML Fraud Insights. The result is a synthetic analytics demonstration only.

## API overview

FastAPI's interactive API documentation is available at `/docs` while the server is running.

| Method and path | Purpose |
|---|---|
| `GET /` | API status |
| `GET /health` | MySQL connectivity check |
| `GET /signin` | Serve the operator sign-in page |
| `POST /auth/login`, `GET /auth/session`, `POST /auth/logout` | Start, inspect, and clear the dashboard session |
| `GET /dashboard` | Serve the dashboard to an authenticated operator |
| `GET /checkout` | Serve the local checkout simulator when `DEBUG=true` |
| `GET /payments/demo/options` | List active demo checkout records when `DEBUG=true` |
| `POST /payments/` | Create an idempotent payment; requires `Idempotency-Key` |
| `POST /payments/{transaction_id}/process` | Run a payment through the provider simulator |
| `POST /payments/{transaction_id}/confirm` | Confirm a pending simulated payment result |
| `PATCH /payments/{transaction_id}/status` | Development-only status update when `DEBUG=true` |
| `POST /webhooks/provider/events` | Receive signed payment and refund status webhooks |
| `POST /refunds/` | Create an idempotent refund; requires `Idempotency-Key` |
| `POST /refunds/{refund_id}/confirm` | Confirm a pending simulated refund |
| `POST /settlements/` | Create a merchant settlement batch |
| `POST /settlements/{settlement_id}/process` | Start settlement processing |
| `POST /settlements/{settlement_id}/confirm` | Confirm the simulated payout result |
| `POST /settlements/{settlement_id}/reconcile` | Compare actual payout amount with expected net amount |
| `GET /analytics/overview` | Combined analytics summary |
| `GET /analytics/payments`, `/refunds`, `/settlements`, `/reconciliation`, `/ledger` | Individual analytics sections |
| `GET /analytics/fraud/predictions/{transaction_id}?model_version=...` | Read-only synthetic ML prediction |

Analytics endpoints accept optional `start_date` and `end_date` query parameters in `YYYY-MM-DD` format. The webhook endpoint accepts `payment.status_updated` events correlated by payment attempt reference and `refund.status_updated` events correlated by refund reference. It expects `X-Provider-Timestamp` and `X-Provider-Signature` headers and validates the body signature against the configured secret.

## Fraud model training and limitations

Training data is generated synthetically by `generate_synthetic_fraud_dataset`; the model is trained and evaluated by `train_and_evaluate_synthetic_fraud_model`. Persist the current demonstration model from the `backend` directory after installing dependencies and configuring the environment:

```powershell
python -c "from app.services.fraud_ml_service import train_and_evaluate_synthetic_fraud_model, persist_trained_fraud_model; result = train_and_evaluate_synthetic_fraud_model(); persist_trained_fraud_model(result); print(result.metadata.model_version)"
```

The printed version is the value to enter in the dashboard. Model files are written under `artifacts/fraud_models` and are ignored by Git. Do not treat the synthetic labels, probability, predicted class, or risk category as evidence of production fraud accuracy. Prediction is analytics-only and is not connected to payment authorization.

## Real-world credit-card fraud benchmark (ULB)

In addition to the synthetic UPI demonstration model above, the project includes an independent offline benchmark model (`ulb-credit-card-fraud-classifier`) trained on the **ULB European Credit Card Fraud Detection** dataset (`mlg-ulb/creditcardfraud` on Kaggle).

- **Dataset characteristics:** 284,807 credit-card transactions over ~2 days with 31 columns (`Time`, PCA features `V1`–`V28`, `Amount`, and binary target `Class`), 492 fraud rows (`0.1727%`), 0 missing values, and 1,081 exact duplicate rows (1,062 legitimate, 19 fraud).
- **Storage location:** Place the downloaded CSV at `data/ulb/creditcard.csv` (or configure `ULB_FRAUD_DATASET_PATH`). The `data/` directory is ignored by Git.
- **Leakage prevention & preprocessing:** Exact duplicates are removed in memory (`283,726` unique rows; `473` fraud, `0.1667%`) before a reproducible stratified 60% / 20% / 20% train/validation/test split. `SimpleImputer` and `StandardScaler` are fitted strictly on the training split inside a `scikit-learn` `Pipeline` with `LogisticRegression(class_weight="balanced")`. The decision threshold is selected on the validation set only, and the test set is evaluated once.
- **Training and evaluation command** (from the repository root, with `backend` on `PYTHONPATH` or from `backend/`):

```bash
PYTHONPATH=backend python3 -c "from app.services.ulb_fraud_ml_service import train_and_evaluate_ulb_fraud_model, persist_ulb_fraud_model; result = train_and_evaluate_ulb_fraud_model(); path = persist_ulb_fraud_model(result); print(path); print(result.metadata.test_metrics)"
```

- **Artifact location:** `artifacts/fraud_models/ulb-credit-card-fraud-classifier/<version>/` (`model.joblib` + `metadata.json` with SHA-256 verification).
- **Limitations:** This model is trained and evaluated on anonymized European credit-card transactions with PCA features `V1`–`V28`, **not** UPI payment transactions. It is not validated on UPI data, does not replace the synthetic UPI prediction pipeline, and is not connected to live payment authorization.

## Tests

Run tests only with an isolated test database. `tests/conftest.py` derives `upi_fraud_system_test` from the configured database URL for the default test mode and refuses unsafe targets; dedicated MySQL test mode has additional identity and schema checks. Prepare and verify the test database separately, and never configure it to point at the development or production database.

From the repository root, after local test configuration is ready:

```powershell
python -m pytest
```

Some unit tests use in-memory SQLite or mocked services; others use the configured test database. Integration tests may require a dedicated MySQL 8 test environment and supporting services. Do not run tests against a database containing data you need to preserve.
