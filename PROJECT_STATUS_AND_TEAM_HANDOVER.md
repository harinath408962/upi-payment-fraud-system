# UPI Payment and Fraud Detection System — Project Status & Team Handover Report

**Report Generation Date:** 2026-12-08  
**Inspected Git Branch:** `handover/dec-2026-project-status` (HEAD: `f75d82d`, aligned with `main` and `origin/main`)  
**Repository:** `~/RVCE/sem5/DBMS/upi-payment-fraud-system`  

---

## 1. Executive Summary

The **UPI Payment and Fraud Detection System** is a multi-role academic DBMS project built with **FastAPI**, **SQLAlchemy**, **MySQL 8**, **Scikit-learn**, **Pandas**, and a static **HTML/CSS/JS** analytics dashboard. All three primary development role branches (`feature/ledger-settlement-reconciliation`, `feature/refund-management`, `feature/role-3`) have been merged into `main`, and a separate **ULB European Credit Card Fraud Detection** real-world benchmark (`ulb-credit-card-fraud-classifier`) has been implemented on `handover/dec-2026-project-status` (currently uncommitted).

- **Completed and Verified:**
  - Python `3.11.9` (`x86_64` macOS `26.7.1`) virtual environment at `backend/.venv` with all 45 packages installed (`pip check` passed with 0 broken requirements).
  - ULB dataset loader, preprocessing pipeline, stratified evaluation, and SHA-256 verified artifact persistence (`artifacts/fraud_models/ulb-credit-card-fraud-classifier/1.0.0/`).
  - 71 ML/fraud unit tests (9 ULB + 62 existing synthetic/risk/analytics tests) passed under `backend/.venv` with `--noconftest`.
- **Implemented, Pending Live MySQL Verification:**
  - All 11 MySQL migrations have been reported as executed on `upi_fraud_system` (19 tables), and `backend/.env` exists locally (254 bytes, contents not inspected). However, **live MySQL integration tests (`tests/integration/`) and end-to-end API/dashboard workflows against `upi_fraud_system` have NOT been executed yet** in this session.
  - The synthetic UPI ML model (`synthetic-fraud-logistic-regression`) has **not** been trained/persisted to `artifacts/fraud_models/` yet, which (alongside an empty `payment_transactions` table) explains the observed `HTTP 404` on `/analytics/fraud/predictions/1` and `/analytics/fraud/predictions/746`.

---

## 2. Current Completion Status

| Area | Status | Evidence & Notes |
|---|---|---|
| **Python 3.11.9 Environment (`backend/.venv`)** | **Completed and verified** | `requirements.txt` repaired (`numpy==2.4.6`, `scipy==1.17.1`); `pip check` clean. |
| **ULB Real-World ML Benchmark** | **Completed and verified** | Trained on `data/ulb/creditcard.csv`; 9 unit tests pass; artifact `1.0.0` persisted. |
| **Synthetic UPI ML & Risk Scoring** | **Implemented, artifact not yet generated** | 62 unit tests pass (`--noconftest`); `synthetic-fraud-logistic-regression` artifact not yet persisted on disk. |
| **MySQL Schema & Migrations** | **Executed externally (unverified in-session)** | 11 SQL scripts audited; user confirmed 19 tables in `upi_fraud_system`. `upi_fraud_system_test` status not verified. |
| **Payment, Refund, Settlement, Webhook, Outbox/Inbox** | **Implemented, not yet integration-tested in this session** | Code and unit/integration tests exist; full `pytest` suite against `upi_fraud_system_test` not yet run. |
| **Reconciliation Exception Resolution** | **Partially implemented** | `ReconciliationException` rows are created on mismatch (`OPEN`), but no API/service endpoint exists to resolve/close them. |
| **Git Branch Readiness** | **Not ready for PR** | 4 modified files and 3 untracked files remain uncommitted on `handover/dec-2026-project-status`. |

---

## 3. Architecture and Module Map

```text
Browser Dashboard (backend/app/static/)
       │ HTTP / JSON + Cookie Auth
       ▼
FastAPI Routes (backend/app/api/routes/) ──► Pydantic Schemas (backend/app/schemas/)
       │
       ▼
Service Layer (backend/app/services/) ──► SQLAlchemy (backend/app/models/, db/session.py) ──► MySQL 8
       │                                                                                        ▲
       └── writes outbox_events ──► Outbox Worker (backend/app/workers/outbox_worker.py) ───────┘

Provider Webhooks ──► HMAC + Timestamp + Receipt Check ──► Payment / Refund Services
                                                        └─► Optional MongoDB Archive (db/mongo.py)
```

| Subsystem | Key Files |
|---|---|
| **App Entry & Config** | `backend/app/main.py`, `backend/app/core/config.py`, `backend/app/core/dashboard_auth.py`, `backend/app/db/session.py`, `backend/app/db/mongo.py` |
| **Payments & Attempts** | `backend/app/api/routes/payments.py`, `backend/app/services/payment_service.py`, `backend/app/services/provider_processing_service.py`, `backend/app/services/provider_simulator.py`, `backend/app/models/payment_transaction.py`, `payment_attempt.py`, `retry_attempt.py` |
| **Refunds & Recovery** | `backend/app/api/routes/refunds.py`, `backend/app/services/refund_service.py`, `backend/app/services/refund_provider_simulator.py`, `backend/app/services/refund_posting_service.py`, `backend/app/models/refund.py`, `merchant_recovery.py`, `settlement_recovery_allocation.py` |
| **Ledger** | `backend/app/services/ledger_account_service.py`, `ledger_posting_service.py`, `refund_posting_service.py`, `settlement_posting_service.py`, `backend/app/utils/repair_missing_payment_ledger.py`, `backend/app/models/ledger_account.py`, `ledger_transaction.py`, `ledger_entry.py` |
| **Settlements & Reconciliation** | `backend/app/api/routes/settlements.py`, `backend/app/services/settlement_service.py`, `backend/app/services/reconciliation_service.py`, `backend/app/models/settlement.py`, `settlement_item.py`, `reconciliation_run.py`, `reconciliation_exception.py` |
| **Webhooks** | `backend/app/api/routes/provider_webhooks.py`, `backend/app/services/provider_webhook_verification.py`, `provider_webhook_receipt_service.py`, `provider_webhook_event_store.py`, `backend/app/models/provider_webhook_receipt.py` |
| **Outbox / Inbox** | `backend/app/services/outbox_service.py`, `outbox_delivery_service.py`, `event_consumer_service.py`, `backend/app/workers/outbox_worker.py`, `backend/app/models/outbox_event.py`, `inbox_event.py` |
| **Fraud Detection & ML** | `backend/app/services/fraud_feature_service.py`, `fraud_risk_service.py`, `synthetic_fraud_dataset.py`, `fraud_ml_service.py`, `fraud_prediction_service.py`, `ulb_fraud_dataset.py`, `ulb_fraud_ml_service.py` |
| **Analytics & Dashboard** | `backend/app/api/routes/analytics.py`, `auth.py`, `dashboard.py`, `health.py`, `backend/app/services/analytics_service.py`, `backend/app/static/dashboard.html`, `dashboard.js`, `dashboard.css`, `signin.html`, `signin.js` |

---

## 4. Role-Wise Implementation Status & Git Integration

### Git & Collaboration Status
- **Current branch:** `handover/dec-2026-project-status` (branched at `f75d82d`, identical to `main` and `origin/main`).
- **Merged PRs on `main`:**
  - `11c5df2`: PR #1 (`feature/ledger-settlement-reconciliation`)
  - `1bc862c`: PR #2 (`feature/refund-management`)
  - `f75d82d`: PR #3 (`feature/role-3`)
- **Remote branches still present:** `origin/feature/payment-processing`, `origin/feature/refund-management`, `origin/feature/ledger-settlement-reconciliation`, `origin/feature/role-3`.
- **Uncommitted changes on `handover/dec-2026-project-status`:**
  - Modified: `.gitignore`, `README.md`, `backend/app/core/config.py`, `requirements.txt`
  - Untracked: `backend/app/services/ulb_fraud_dataset.py`, `backend/app/services/ulb_fraud_ml_service.py`, `tests/unit/test_ulb_fraud_dataset.py`
- **PR readiness:** **Not ready** — uncommitted ULB files must be reviewed/committed, and the full MySQL test suite must be executed against `upi_fraud_system_test`.

### Role 1 (Core Payments, Ledger & Settlement Foundation)
- **Implemented:** Payment creation with `Idempotency-Key` & SHA-256 request hash, `PaymentAttempt`/`RetryAttempt` tracking, provider simulation (`provider_simulator.py`), double-entry `LedgerAccount`/`LedgerTransaction`/`LedgerEntry` postings, `Settlement`/`SettlementItem` batching, `ReconciliationRun`/`ReconciliationException` creation, initial schema (`01`–`05`).
- **Important files:** `payment_service.py`, `provider_simulator.py`, `ledger_account_service.py`, `ledger_posting_service.py`, `settlement_service.py`, `reconciliation_service.py`, `database/schema/01_*.sql`–`05_*.sql`.
- **Tests & verification:** Unit tests exist (`test_payment_service.py`, `test_settlement_service.py`, `test_reconciliation_service.py`), **not yet executed in this session** (require `upi_fraud_system_test`).
- **Remaining work:** Add `ReconciliationException` resolution workflow/endpoint; sync `account_scope_key` generated column into `backend/app/models/ledger_account.py`.

### Role 2 (Refunds, Fraud Features, Risk Scoring & Synthetic ML)
- **Implemented:** Idempotent refund creation (`REF-<UUID>`), pre/post-settlement `MerchantRecovery` & `SettlementRecoveryAllocation`, refund ledger postings, `06_refund_schema.sql`, causal fraud feature engineering (`fraud_feature_service.py`), rule-based risk scoring (`fraud_risk_service.py`), synthetic dataset & ML baseline (`synthetic_fraud_dataset.py`, `fraud_ml_service.py`, `fraud_prediction_service.py`).
- **Important files:** `refund_service.py`, `refund_provider_simulator.py`, `refund_posting_service.py`, `fraud_feature_service.py`, `fraud_risk_service.py`, `synthetic_fraud_dataset.py`, `fraud_ml_service.py`, `fraud_prediction_service.py`, `database/schema/06_refund_schema.sql`.
- **Tests & verification:** 62 fraud/ML/analytics unit tests **passed** (`--noconftest`). `test_refund_service.py` (29 tests) **not yet executed** (requires `upi_fraud_system_test`).
- **Remaining work:** Train and persist `synthetic-fraud-logistic-regression` `1.0.0` for live dashboard demos; align `create_refund` `idempotency_key` stripping/length check and concurrent duplicate handling with `create_payment`.

### Role 3 (Webhooks, Outbox/Inbox Worker, Analytics & Dashboard)
- **Implemented:**
  - *Payment & Refund Enhancements:* Two-phase `process_provider_payment`, `attempt_reference` (`11_role3_payment_attempt_reference.sql`), stale-attempt late-success reconciliation outbox events, `process_provider_refund_webhook_result`.
  - *Provider Webhook Correlation:* HMAC-SHA256 + 300s timestamp verification (`provider_webhook_verification.py`), `ProviderWebhookReceipt` deduplication (`10_role3_provider_webhook_receipts.sql`), optional MongoDB raw-event archival.
  - *Outbox/Inbox Processing:* `SKIP LOCKED` batch claiming, lease reclamation, exponential retry backoff, secret-redacting error logging, `InboxEvent` deduplication (`07`–`09_*.sql`, `outbox_worker.py`).
  - *Dashboard & Analytics:* Currency-grouped `/analytics/*` endpoints, PBKDF2 + HMAC-signed cookie auth (`dashboard_auth.py`), `signin.html` & `dashboard.html` with ML Fraud Insights form.
- **Important files:** `provider_webhooks.py`, `provider_processing_service.py`, `outbox_delivery_service.py`, `event_consumer_service.py`, `outbox_worker.py`, `analytics.py`, `analytics_service.py`, `dashboard_auth.py`, `backend/app/static/*`.
- **Tests & verification:** `test_analytics_ml_routes.py` (8 tests) **passed** (`--noconftest`). Remaining Role 3 unit and MySQL integration tests (`test_outbox_mysql_integration.py`, `test_provider_webhook_receipt_mysql_integration.py`, `test_refund_webhook_persistence_mysql_integration.py`) **not yet executed** in this session.
- **Remaining work:** Execute MySQL integration tests against `upi_fraud_system_test`; configure `PROVIDER_WEBHOOK_SECRET` and dashboard auth in `backend/.env` for live demos.

---

## 5. Database Status

- **Target database:** `upi_fraud_system` on MySQL Community Server `8.0.46` (`mysql+pymysql` via `backend/app/db/session.py`, `SET time_zone = '+00:00'`).
- **Migration scripts (`database/schema/`):**
  1. `01_initial_schema.sql` — `merchants`, `customers`, `payment_methods`, `payment_transactions`, `payment_attempts`, `retry_attempts`
  2. `02_financial_schema.sql` — `ledger_accounts`, `settlements`, `ledger_transactions`, `ledger_entries`, `settlement_items`, `reconciliation_runs`, `reconciliation_exceptions`
  3. `03_outbox_schema.sql` — `outbox_events`
  4. `04_ledger_account_integrity.sql` — adds `account_scope_key` (`GENERATED ALWAYS AS ... STORED`) & `uq_ledger_account_scope` to `ledger_accounts` *(no `USE` statement)*
  5. `05_settlement_item_unique_transaction.sql` — adds `uq_settlement_item_transaction` *(no `USE` statement)*
  6. `06_refund_schema.sql` — `refunds`, `merchant_recoveries`, `settlement_recovery_allocations` *(no `USE` statement)*
  7. `07_role3_outbox_upgrade.sql` — generalizes `outbox_events` (`aggregate_type`, `aggregate_id`, `next_retry_at`, `locked_at`, `last_error`)
  8. `08_role3_outbox_worker_upgrade.sql` — adds `claim_token` & `idx_outbox_processing_lease`
  9. `09_role3_inbox_schema.sql` — `inbox_events` (`uq_inbox_outbox_event`, `fk_inbox_outbox_event`)
  10. `10_role3_provider_webhook_receipts.sql` — `provider_webhook_receipts` (`uq_provider_webhook_event`)
  11. `11_role3_payment_attempt_reference.sql` — adds `attempt_reference` (`NOT NULL`, `uq_payment_attempt_reference`) via temporary procedure *(no `USE`, uses `DELIMITER //`)*
- **Execution status:** User confirmed all 11 migrations completed on `upi_fraud_system` (19 InnoDB tables). Not independently queried in this read-only handover check.
- **Known database limitations:**
  - `backend/app/models/ledger_account.py` omits `account_scope_key` and `uq_ledger_account_scope` (present in SQL script `04`).
  - `tests/conftest.py` derives `upi_fraud_system_test` from `backend/.env`; `upi_fraud_system_test` must also be created and migrated before running `pytest` with DB fixtures.

---

## 6. Fraud Detection and Machine Learning Status

### Model A — Synthetic UPI Fraud Model (`synthetic-fraud-logistic-regression`)
- **Pipeline:** `synthetic_fraud_dataset.py` → `fraud_feature_service.py` → `fraud_ml_service.py` (`ColumnTransformer` + `LogisticRegression(class_weight="balanced")`, chronological split with 1-day embargo) → `fraud_prediction_service.py` → `GET /analytics/fraud/predictions/{transaction_id}`.
- **Status:** Code and 62 unit tests pass, **but no model artifact is currently persisted under `artifacts/fraud_models/synthetic-fraud-logistic-regression/`**.

### Model B — ULB Real-World Credit Card Benchmark (`ulb-credit-card-fraud-classifier`)
- **Dataset:** `data/ulb/creditcard.csv` (144 MB, ignored by `/data/` in `.gitignore`).
  - Raw: `284,807` rows, `31` columns (`Time`, `V1`–`V28`, `Amount`, `Class`), `0` missing values, `492` fraud (`0.1727%`).
  - In-memory deduplication removed `1,081` exact duplicates (`1,062` legitimate, `19` fraud) → `283,726` unique rows (`473` fraud, `0.1667%`) to prevent cross-split leakage.
- **Pipeline (`ulb_fraud_ml_service.py`):** Stratified 60/20/20 split (`170,235` / `56,745` / `56,746`, seed `20261202`), `SimpleImputer(strategy="median")` + `StandardScaler` fitted strictly on training data, `LogisticRegression(class_weight="balanced")`, validation F1 threshold (`0.9999999934964356`).
- **Persisted Artifact:** `artifacts/fraud_models/ulb-credit-card-fraud-classifier/1.0.0/` (`model.joblib`, `metadata.json`).
- **Verified Evaluation Metrics:**
  - **Train:** Precision `0.8745`, Recall `0.7606`, F1 `0.8136`, PR-AUC `0.7341`, ROC-AUC `0.9903`, CM `[[169920, 31], [68, 216]]`
  - **Validation:** Precision `0.8471`, Recall `0.7660`, F1 `0.8045`, PR-AUC `0.7206`, ROC-AUC `0.9647`, CM `[[56638, 13], [22, 72]]`
  - **Test (evaluated once):** Precision **`0.9130`**, Recall **`0.6632`**, F1 **`0.7683`**, PR-AUC **`0.7235`**, ROC-AUC **`0.9671`**, CM **`[[56645, 6], [32, 63]]`**
- **Explicit Limitation:** ULB contains **anonymized European credit-card transactions** (`V1`–`V28` PCA features), **not UPI transactions**. It does **not** validate UPI fraud detection and is not connected to live UPI payment prediction or authorization.

---

## 7. Environment and Setup Instructions

- **OS & Architecture:** macOS `26.7.1`, Intel `x86_64`
- **Python & Venv:** Python `3.11.9` at `backend/.venv/bin/python` (45 packages installed; `pip check` clean)
- **Required Env Vars (`backend/.env` — names only):**
  - Mandatory: `DATABASE_URL` (`mysql+pymysql://root:<PASSWORD>@127.0.0.1:3306/upi_fraud_system`)
  - Auth (when `DASHBOARD_AUTH_ENABLED=true`): `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD_HASH`, `DASHBOARD_SESSION_SECRET`, `DASHBOARD_COOKIE_SECURE=false` (for local HTTP)
  - Optional: `DASHBOARD_AUTH_ENABLED`, `PROVIDER_WEBHOOK_SECRET` (≥ 32 chars for webhook endpoint), `MONGODB_ENABLED=false` (MongoDB is optional), `DEBUG=false`, `FRAUD_MODEL_ARTIFACT_DIR`, `ULB_FRAUD_DATASET_PATH`
- **Backend Startup (from `backend/`):**
  ```bash
  cd backend
  source .venv/bin/activate
  uvicorn app.main:app --reload
  ```
- **Outbox Worker (optional, second terminal from `backend/`):**
  ```bash
  cd backend
  source .venv/bin/activate
  python -m app.workers.outbox_worker
  ```
- **URLs:** Dashboard `http://127.0.0.1:8000/dashboard` (or `/signin`), API Docs `http://127.0.0.1:8000/docs`, Health `http://127.0.0.1:8000/health`.

---

## 8. Testing and Verification Report

### Executed & Passed
- **Command:**
  ```bash
  DATABASE_URL=mysql+pymysql://placeholder:placeholder@localhost:3306/upi_fraud_system PYTHONPATH=backend backend/.venv/bin/python -m pytest --noconftest tests/unit/test_ulb_fraud_dataset.py tests/unit/test_fraud_ml_service.py tests/unit/test_fraud_prediction_service.py tests/unit/test_synthetic_fraud_dataset.py tests/unit/test_fraud_risk_service.py tests/unit/test_analytics_ml_routes.py -v
  ```
- **Result:** **71 passed in 98.74s** (0 failed, 0 skipped):
  - `test_ulb_fraud_dataset.py`: 9 passed
  - `test_fraud_ml_service.py`: 9 passed
  - `test_fraud_prediction_service.py`: 18 passed
  - `test_synthetic_fraud_dataset.py`: 11 passed
  - `test_fraud_risk_service.py`: 16 passed
  - `test_analytics_ml_routes.py`: 8 passed

### Not Executed Yet
- Remaining 28 unit test files in `tests/unit/` (228 tests) and all 3 MySQL integration test files in `tests/integration/` (20 tests) were **not** executed because `upi_fraud_system_test` setup/migration has not been verified yet.

### Investigation of Observed `HTTP 404` on `/analytics/fraud/predictions/1` and `/analytics/fraud/predictions/746`
- **Root Cause:** **Expected missing data / missing model artifact — NOT a code or routing bug.**
- Per `backend/app/api/routes/analytics.py` (lines 222–243) and `backend/app/static/dashboard.js` (lines 479–488), `GET /analytics/fraud/predictions/{transaction_id}?model_version=...` returns `404` when either:
  1. `PaymentTransaction` ID `1` or `746` does not exist in `upi_fraud_system.payment_transactions` (`detail: "Payment transaction not found"`), **or**
  2. The requested `model_version` does not exist under `artifacts/fraud_models/synthetic-fraud-logistic-regression/` (`detail: "Unknown fraud model version '...'"`) — and the synthetic model has not been trained/persisted yet.

### Known Warning
- Loading `ulb-credit-card-fraud-classifier/1.0.0` inside `backend/.venv` emits `InconsistentVersionWarning` (`scikit-learn` `1.9.0` → `1.9.1`) because the artifact was saved before `backend/.venv` (`1.9.1`) was installed. Re-training inside `backend/.venv` resolves this.

---

## 9. Known Bugs and Limitations

1. **`ReconciliationException` has no resolution endpoint:** Mismatches create `OPEN` exceptions, but there is no API/service to mark them resolved.
2. **Schema-model mismatch (`ledger_account.py`):** Missing `account_scope_key` generated column and `uq_ledger_account_scope`.
3. **Refund idempotency inconsistency (`refund_service.py`):** `create_refund` does not strip/validate `idempotency_key` length `<= 100` before insert and returns `409` instead of the existing matching refund on concurrent duplicate key races.
4. **`tests/conftest.py` vs `tests/integration/` conflict:** Setting `RUN_DEDICATED_MYSQL_UNIT_TESTS=1` globally causes `test_outbox_mysql_integration.py` and `test_provider_webhook_receipt_mysql_integration.py` to fail because they assert `upi_fraud_system_test`.
5. **ULB model scope:** Trained on anonymized credit-card PCA features (`V1`–`V28`); not applicable to live UPI transactions.

---

## 10. Prioritized Pending Tasks

### P0 — Critical Blockers (Required Before Demo / Merge)
1. **Train & persist synthetic UPI model (`1.0.0`)**
   - *Files:* `backend/app/services/fraud_ml_service.py`
   - *Dependencies:* `backend/.venv`, `backend/.env`
   - *Verification:* `artifacts/fraud_models/synthetic-fraud-logistic-regression/1.0.0/model.joblib` & `metadata.json` exist; `/analytics/fraud/predictions/{id}?model_version=1.0.0` returns `200` for an existing transaction.
2. **Create & migrate `upi_fraud_system_test` and run full `pytest` suite**
   - *Files:* `database/schema/01`–`11`, `tests/conftest.py`
   - *Dependencies:* Running MySQL 8.0.46, `backend/.env`
   - *Verification:* `backend/.venv/bin/python -m pytest` passes all unit and MySQL integration tests.
3. **Run end-to-end API & dashboard verification against `upi_fraud_system`**
   - *Files:* `backend/app/main.py`, `backend/app/static/dashboard.html`
   - *Dependencies:* `backend/.env`, `uvicorn`, seeded demo merchant/customer/payment method
   - *Verification:* `/health` returns `200`; payment → process → refund → settlement → reconciliation → fraud prediction → dashboard all succeed.

### P1 — Required for Clean Handover & PR
4. **Re-train ULB `1.0.0` artifact inside `backend/.venv` (`scikit-learn 1.9.1`)** *(or bump version)* to eliminate `InconsistentVersionWarning`.
5. **Review and commit ULB integration changes** on `handover/dec-2026-project-status` (`.gitignore`, `README.md`, `config.py`, `requirements.txt`, `ulb_fraud_dataset.py`, `ulb_fraud_ml_service.py`, `test_ulb_fraud_dataset.py`, `PROJECT_STATUS_AND_TEAM_HANDOVER.md`).
6. **Sync `account_scope_key` in `backend/app/models/ledger_account.py`** (Role 1/3).

### P2 — Improvements & Optional Work
7. **Add `ReconciliationException` resolution endpoint/service** (Role 1/3).
8. **Align `create_refund` idempotency handling with `create_payment`** (Role 2).
9. **Add `Path(..., gt=0)` validation** to `payments.py`, `refunds.py`, `settlements.py` path params.

---

## 11. Instructions for the Next Developer

1. **Branch to continue from:** Continue from `handover/dec-2026-project-status` (review `git status --short` and commit the ULB changes before merging into `main`).
2. **Local setup:**
   - Ensure MySQL `8.0.46` is running and `upi_fraud_system` + `upi_fraud_system_test` have all 11 scripts from `database/schema/` applied in order (`01` → `11`).
   - Activate `backend/.venv` (`source backend/.venv/bin/activate`) — do **not** use system Python.
   - Configure `backend/.env` from `backend/.env.example` (set `DATABASE_URL`, `DASHBOARD_COOKIE_SECURE=false` for local HTTP, and `PROVIDER_WEBHOOK_SECRET` if testing webhooks).
3. **Start backend & train synthetic model (from `backend/`):**
   ```bash
   python -c "from app.services.fraud_ml_service import train_and_evaluate_synthetic_fraud_model, persist_trained_fraud_model; r = train_and_evaluate_synthetic_fraud_model(); persist_trained_fraud_model(r); print(r.metadata.model_version)"
   uvicorn app.main:app --reload
   ```
4. **Run tests (from repo root):**
   ```bash
   backend/.venv/bin/python -m pytest
   ```
5. **Before merging into `main`:** Verify `git status --short` shows no `.env`, `data/`, or `artifacts/` tracked, and all `pytest` unit + integration tests pass.

---

## 12. Final Handover Checklist

- [x] Python `3.11.9` `x86_64` virtual environment (`backend/.venv`) installed and `pip check` clean
- [x] ULB dataset (`data/ulb/creditcard.csv`) protected by `.gitignore` (`/data/`)
- [x] ULB benchmark model trained, evaluated, and persisted (`1.0.0`)
- [x] 71 fraud/ML unit tests passing (`--noconftest`)
- [ ] Synthetic UPI model (`1.0.0`) trained and persisted for dashboard demo
- [ ] `upi_fraud_system_test` created/migrated and full `pytest` suite executed
- [ ] End-to-end Workflows A–G verified against live MySQL `upi_fraud_system`
- [ ] Uncommitted ULB changes reviewed and committed on `handover/dec-2026-project-status`
