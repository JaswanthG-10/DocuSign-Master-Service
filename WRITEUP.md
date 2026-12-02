# Implementation Writeup — `docusign-master-service`

## 1. What Was Built

The full `docusign-master-service` microservice has been implemented per `DESIGN.md`:

- **Configuration & Security Validation (`app/config.py`, `app/logging_config.py`, `app/utils/`)**:
  - Environment-driven `Settings` grouped by App, Database, DocuSign, Rate Limiting, Pagination, MinIO, Resilience, HMAC, Encryption, and Health Checks.
  - Fail-fast validation in `staging` and `production` rejecting placeholder secrets, disabled HMAC, or `DEBUG=True`.
  - Structured JSON logging with regex-based secret redaction (`SecretRedactingFilter`), plus `deep_serialize`, `calculate_duration`, `build_pagination_info`, and Fernet `Encrypter`.
- **Database & Migrations (`app/db.py`, `app/models/`, `alembic/`)**:
  - Async SQLAlchemy 2.x models for `jobs`, `job_checkpoints`, `audit_logs`, and `failed_external_calls`.
  - Initial Alembic migration (`0001_initial_schema.py`) creating all four tables and indexes.
- **DocuSign Auth & API Clients (`app/clients/docusign_auth.py`, `app/clients/docusign_api.py`)**:
  - `DocuSignAuthClient` supporting RS256 JWT Grant token exchange, in-memory token caching until near expiry, `/oauth/userinfo` account/base URI discovery, and `/api/validate-credentials`.
  - `DocuSignAPIClient` supporting `list_envelopes` (`from_date` required, `start_position`/`count`/`next_uri` paging), `get_envelope_recipients`, `get_envelope_documents`, and `list_templates`.
- **Resilience (`app/resilience/`)**:
  - `rate_limiter.py`: Intercepts HTTP 429 before retry logic, parses `Retry-After` (with configured default fallback), sleeps, and retries up to `DOCUSIGN_MAX_RETRIES_ON_429` without consuming the generic retry budget.
  - `retry.py`: `is_retryable` handles timeouts, connection errors, and HTTP 500/502/503/504 (excluding 429); `retry_call` wraps external DocuSign and MinIO calls with bounded backoff + jitter.
  - `dlq.py`: `write_to_dlq` scrubs sensitive keys/PEM blocks, caps payload size (`DLQ_PAYLOAD_MAX_BYTES`), persists to `failed_external_calls`, and never raises.
- **Job Lifecycle & Extraction (`app/services/job_service.py`, `app/services/extraction_service.py`)**:
  - Full state machine (`PENDING -> FETCHING_ENVELOPES -> FETCHING_DETAILS -> NORMALIZING -> UPLOADING_TO_MINIO -> COMPLETED`, plus `FAILED`, `CANCELLED`, `CRASHED`).
  - Background extraction saving each raw page to disk, updating heartbeats, checking cancellation between pages/envelopes, checkpointing `envelopes`, `details`, and `templates`, and resuming cleanly without re-fetching completed work.
  - Startup detection marking abandoned in-progress jobs as `CRASHED` (with optional auto-resume flag).
- **Normalization & MinIO (`app/normalizers/`, `app/clients/minio_client.py`, `app/services/normalization_service.py`)**:
  - `EnvelopeNormalizer`, `RecipientNormalizer`, `DocumentNormalizer`, and `TemplateNormalizer` flattening nested objects into `snake_case` tables with `envelope_id` foreign key.
  - Parquet (`pandas`/`pyarrow`) and JSON output generation, MinIO uploads to `docusign/{table_name}/glynac_organization_id={org_id}/processing_date={YYYY-MM-DD}/{table_name}.parquet`, and local raw/staging cleanup on success.
- **API, HMAC Auth & Audit (`app/routers/`, `app/security/hmac_auth.py`, `app/services/audit_service.py`, `app/main.py`)**:
  - Dual-key HMAC-SHA256 authentication (`coordinator` full access, `engineer` GET-only) with canonical string signing, timestamp freshness window, and nonce replay protection.
  - Fire-and-forget non-blocking `AuditService.write_audit` recording all auth outcomes and API actions.
- **Packaging (`Dockerfile`, `docker-compose.yml`, `Makefile`, `.env.example`, `README.md`)**:
  - Single-image Dockerfile, `docker-compose.yml` with PostgreSQL + MinIO + healthcheck on `/api/health`, and signed request helper script.

## 2. What Was Tested & Confirmed Working

All 25 automated tests in the `pytest` suite (`tests/test_phase1_foundation.py` through `tests/test_phase5_api_hmac_and_audit.py`) were executed and passed using mocked DocuSign HTTP responses (`respx`), mocked MinIO SDK client calls, and an async SQLite database:

- Production/staging fail-fast config validation, utilities (`deep_serialize`, `calculate_duration`, `build_pagination_info`, `Encrypter`), and Alembic `upgrade head` creating all 4 tables.
- JWT Grant assertion signing/claims verification, token caching, `/oauth/userinfo` base URI resolution, and `consent_required` error handling.
- Paging across multiple envelope pages, recipient/document/template calls, 429 `Retry-After` handling without consuming retry budget, 429 exhaustion, transient 502/503 retries, and scrubbed/capped DLQ persistence.
- `JobService` credential encryption, stale-heartbeat crash detection, startup recovery, old job cleanup, `ExtractionService` background extraction to disk, and checkpoint-based resume skipping completed envelopes.
- All 4 normalizers, Parquet serialization/readback via `pyarrow`, canonical MinIO key path generation, and cleanup after upload.
- FastAPI endpoints (`/api/health`, `/api/stats`, `/api/validate-credentials`, `/api/scan/*`, `/api/normalization/*`, `/api/maintenance/*`, `/api/audit/*`), dual-key HMAC enforcement (missing header, expired timestamp, invalid signature, replayed nonce, engineer GET-only 403), and fire-and-forget audit log persistence.

## 3. What Is Incomplete / Requires External Infrastructure

- **Live DocuSign Sandbox Integration**: Tested against `respx` HTTP mocks rather than a live `account-d.docusign.com` sandbox account (no sandbox Integration Key, User ID, or RSA keypair was provided in this environment).
- **Docker Compose / Live PostgreSQL & MinIO Verification**: `docker` is not installed in the local Windows build environment, so `docker compose up --build` against live PostgreSQL 16 and MinIO containers was not executed here and should be verified in a Docker-enabled environment.
- **Distributed Multi-Worker Nonce Store**: `NonceStore` is currently an in-memory TTL store; this fits the single-task-per-environment deployment model in `DESIGN.md` §10.9, but would need a PostgreSQL-backed or shared store if horizontally scaled to multiple API replicas.
