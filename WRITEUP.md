# Implementation Writeup — `docusign-master-service`

## 1. What I Built

A production-structured FastAPI microservice (`docusign-master-service`) that extracts envelope, recipient, document, and template data from the DocuSign eSignature REST API v2.1 on demand, normalizes nested JSON into typed flat tables (`envelopes`, `recipients`, `documents`, `templates`), writes Parquet (or JSON) atomically, and publishes them to MinIO.

Key components:
- **Foundation & Auth (`app/config.py`, `app/db.py`, `app/models/`, `alembic/`, `app/clients/docusign_auth.py`, `app/logging_config.py`, `app/utils/`)**:
  - Environment-driven `Settings` with strict fail-fast startup validation in `staging`/`production` (refuses placeholder secrets, disabled HMAC, or `DEBUG=true`, and enforces `CRASH_TIMEOUT_MINUTES * 60 > HEARTBEAT_INTERVAL_SECONDS`).
  - Async SQLAlchemy 2.x models and Alembic initial migration (`0001_initial_schema.py`) for `jobs`, `job_checkpoints`, `audit_logs`, and `failed_external_calls`.
  - `DocuSignAuthClient` performing RS256 JWT Grant authentication, near-expiry token caching, and one-time `/oauth/userinfo` base URI/account discovery.
  - Structured JSON logging with secret-redacting filters and Fernet `Encrypter` for encrypting per-scan credentials at rest.
- **Resilience & DocuSign API Client (`app/clients/docusign_api.py`, `app/resilience/`)**:
  - `DocuSignAPIClient` with `start_position`/`count`/`next_uri` paging, automatic one-time `401` token refresh, and tuple-unpackable `(records, next_position)` page results.
  - Dedicated HTTP `429` rate-limiter (`handle_rate_limit_response`) honoring `Retry-After` (or configured default) before generic retries without consuming the retry budget, capped by `DOCUSIGN_MAX_RETRIES_ON_429`.
  - Bounded retry with jitter (`retry_call`) for timeouts, connection errors, and `500/502/503/504`, feeding exhausted calls into a scrubbed, byte-capped DLQ (`write_to_dlq`).
- **Job Lifecycle & Extraction (`app/services/job_service.py`, `app/services/extraction_service.py`)**:
  - Enforced state machine (`PENDING -> FETCHING_ENVELOPES -> FETCHING_DETAILS -> NORMALIZING -> UPLOADING_TO_MINIO -> COMPLETED`, plus `FAILED`, `CANCELLED`, `CRASHED`).
  - Background extraction saving atomic raw JSON pages (`data/{scan_id}/{envelopes,details,templates}`), batched detail checkpoints, per-page/item cancellation checks, independent background heartbeat task (`_heartbeat_loop`), startup recovery marking abandoned jobs `CRASHED`, and resume skipping completed pages/envelopes.
- **Normalization & MinIO (`app/normalizers/`, `app/services/normalization_service.py`, `app/clients/minio_client.py`)**:
  - `EnvelopeNormalizer`, `RecipientNormalizer`, `DocumentNormalizer`, and `TemplateNormalizer` with UTC timestamp coercion, typed integers/booleans, real nulls, no deduplication, and no PII masking.
  - Explicit `pyarrow.Schema` per table so empty and populated Parquet files share identical schemas, atomic writes to `data/{scan_id}/normalized/`, canonical MinIO upload paths (`docusign/{table_name}/glynac_organization_id={org_id}/processing_date={YYYY-MM-DD}/{table_name}.parquet`), and post-upload cleanup (retaining local data on failure).
- **API, HMAC Security & Audit (`app/routers/`, `app/security/hmac_auth.py`, `app/services/audit_service.py`, `app/main.py`)**:
  - All `/api/scan/*`, `/api/normalization/*`, `/api/maintenance/*`, `/api/validate-credentials`, and `/api/audit/*` endpoints protected by `Depends(hmac_auth_required)`, plus unauthenticated `/api/health` and `/api/stats`.
  - Dual-key HMAC-SHA256 verification (`coordinator` full access, `engineer` `GET`-only), `HMAC_CLIENT_CONFIG` client lookup (`unknown_client` rejected with `401`), timestamp freshness window (past & future), TTL-evicted `NonceStore` replay protection, configurable `HMAC_INCLUDE_QUERY_STRING`, and non-blocking fire-and-forget `AuditService.write_audit`.
- **Packaging, Scripts & Docs (`Dockerfile`, `docker-compose.yml`, `deploy/nomad/docusign-master-service.nomad.hcl`, `Makefile`, `scripts/dev.ps1`, `scripts/sign_request.py`, `README.md`, `DESIGN.md`)**:
  - Multi-stage non-root `Dockerfile`, Compose stack with Postgres + MinIO + one-shot migration + healthchecks, Nomad HCL template with Vault secrets, PowerShell helpers, and `.env.example`.

## 2. How It Was Tested

- **Automated Test Suite (`python -m pytest --cov=app --cov-report=term-missing -v`)**:
  - **46 passed, 0 failed, 0 skipped** across all 5 test modules (`test_phase1_foundation.py`, `test_phase2_resilience_and_api_client.py`, `test_phase3_extraction.py`, `test_phase4_normalization.py`, `test_phase5_api_hmac_and_audit.py`), achieving **90% overall statement coverage** (no module under 70%).
  - All DocuSign HTTP calls were mocked with `respx` (`httpx`), MinIO SDK calls were mocked with `unittest.mock.MagicMock`, and database tests ran against async SQLite (`aiosqlite`) plus Alembic `upgrade head` and `downgrade base` on SQLite.
- **Linter (`python -m ruff check .`)**: Passed with 0 errors after fixing import order in `alembic/versions/0001_initial_schema.py`.
- **Type Checker (`python -m mypy app`)**: Installed `mypy 2.4.1`, but execution on this Windows host was blocked by Windows Application Control policy (`ImportError: DLL load failed while importing internal: An Application Control policy has blocked this file`).
- **Secrets Scan**: Verified `.env`, `keys/`, `*.pem`, and `*.key` are ignored in `.gitignore` and absent from `git ls-files` and `git log --all -p` (only synthetic unit-test fixture strings appear in test files).
- **Smoke Scripts & Docker**: `scripts/smoke_phase2.py` and `scripts/smoke_phase4.py` are the **only** smoke scripts in the repository (there is no `smoke_phase3.py`). Neither script was run against live services because no DocuSign sandbox `.env` credentials exist locally, and Docker CLI/Daemon is not installed in this Windows environment so `docker build` / `docker compose up` were **not run**. The live DocuSign sandbox run, a real Docker run, and a real PostgreSQL run remain **unverified** until the user executes them or the GitHub Actions `docker-smoke` CI run is green.

## 3. What Works

- Config validation (fail-fast in staging/production), Fernet encryption, structured JSON secret-redacting logging, and Alembic schema migrations.
- DocuSign JWT signing, near-expiry token caching, `/oauth/userinfo` resolution, envelope/template paging, automatic `401` single refresh, `429 Retry-After` sleeps without consuming retry budget, transient `503` retries, and scrubbed/capped DLQ persistence.
- Background scan execution, independent background heartbeat task during `429` waits, state machine transition enforcement, atomic local JSON writes, batched detail checkpoints, clean cancellation, crash detection, and checkpoint-based resume.
- All 4 normalizers, explicit `pyarrow` schemas (empty and non-empty Parquet round-trips), MinIO canonical key uploads, post-upload cleanup, and failure retention.
- FastAPI routers, dual-key HMAC authentication, query-string signing toggle, replay protection, non-blocking audit logging, and `/api/health` 503 degradation checks.

## 4. What Is Incomplete or Untested

- **Live DocuSign Developer Sandbox (`account-d.docusign.com`)**: `scripts/smoke_phase2.py` and `scripts/smoke_phase4.py` must be executed once real sandbox credentials are added to `.env`.
- **Live PostgreSQL 16 + MinIO via Docker Compose**: `docker build`, `docker compose up --build`, `alembic upgrade head` against PostgreSQL, and `GET /api/health` inside containers must be verified on a Docker-enabled host.
- **Static Type Checking (`mypy app`)**: Blocked by Windows Application Control on this machine; run `mypy app` inside Linux/CI or Docker to confirm type cleanliness.

## 5. Known Limitations

- **Single-Instance `NonceStore`**: Replay protection uses an in-memory TTL dictionary; horizontal scaling across multiple API replicas requires replacing `NonceStore` with a shared Redis or PostgreSQL table.
- **Windows `pycryptodome` Native DLL Fallback**: Windows Application Control blocks `Crypto.Util._cpuid_c.pyd` when `minio` eagerly imports `MinioAdmin`; `app/clients/minio_client.py` applies a `win32`-only `minio.crypto` stub with a logged warning (never activated on Linux/Docker).
- **`EnvelopeNormalizer` `custom_fields` Representation**: Custom fields are stored as a JSON string in `envelopes.custom_fields` rather than a separate normalized child table.

## 6. Issues Found by Independent Testing and Fixed

1. **`greenlet` missing from `requirements.txt` (HIGH)**: Updated [requirements.txt](file:///C:/Users/jaswa/Downloads/Docu%20sign%20master%20service/requirements.txt) to specify `sqlalchemy[asyncio]>=2.0.35` and `greenlet>=3.0` explicitly. Verified `pip install -r requirements.txt` installs `greenlet` and `SQLAlchemy` in a clean temp venv; runtime import inside the temp venv on this Windows host was blocked by Windows Smart App Control on newly-downloaded SQLAlchemy `.pyd` DLLs (`_cache_key_cy`/`_result_cy`), while the main environment (`pytest -v --cov=app`) passes 46/46 tests. Not yet verified inside Docker (Docker unavailable locally).
2. **MinIO healthcheck using missing `curl` (MEDIUM)**: Pinned `minio` in [docker-compose.yml](file:///C:/Users/jaswa/Downloads/Docu%20sign%20master%20service/docker-compose.yml) to `minio/minio:RELEASE.2024-11-07T00-52-20Z` and switched healthcheck to `["CMD", "mc", "ready", "local"]`. **UNVERIFIED** at runtime locally because Docker is not installed on this machine; must be verified with `docker-compose up -d` and `docker-compose ps`.
3. **Bogus `envelope_id` foreign_key on `templates` (LOW)**: Changed `SupportedObjectInfo.foreign_key` to `str | None = None`, set `"foreign_key": None` for `"template"` in `SUPPORTED_OBJECTS_CATALOG`, removed `envelope_id` from `TemplateNormalizer`, `TABLE_SCHEMAS["templates"]`, and `README.md`, and verified in `test_phase4_normalization.py` and `test_phase5_api_hmac_and_audit.py`.
4. **Ruff import-order errors in `alembic/versions/0001_initial_schema.py` (COSMETIC)**: Ran `ruff check . --fix`, added `ruff>=0.6.0` (and `pytest-cov>=5.0.0`) to `requirements.txt`, verified `ruff check .` reports 0 errors, and verified `alembic upgrade head` followed by `alembic downgrade base` on a fresh SQLite DB.
5. **`started_at` null when failing during DocuSign auth (COSMETIC)**: Added `JobService.mark_started(scan_id)` called at the top of `ExtractionService._execute_scan` before auth, ensuring `started_at` and `duration_seconds` are populated on auth failures; verified with `test_auth_failure_sets_started_at_completed_at_and_duration`.

## 7. Items to Confirm With the Coordinator Team

1. **Canonical Signing Format**: Confirm `METHOD\nPATH\nTIMESTAMP\nNONCE\nSHA256(BODY)` with lowercase hex HMAC-SHA256 in `X-DS-Signature`.
2. **Query String Inclusion (`HMAC_INCLUDE_QUERY_STRING`)**: Default is `false` (`PATH` excludes `?query`). Confirm whether Coordinator signs path-only (`false`) or path+query (`true`).
3. **Timestamp Format & Window**: Confirm Unix epoch seconds in `X-DS-Timestamp` and the `±300s` (`HMAC_SIGNATURE_MAX_AGE`) freshness window.
4. **Client IDs & Shared Secrets**: Agree on `HMAC_CLIENT_CONFIG` client IDs (e.g., `coordinator-1`, `engineer-1`) and exchange `HMAC_SECRET_KEY_CORE` / `HMAC_SECRET_KEY_ENGINEER` out-of-band.
5. **MinIO Bucket & Credentials**: Confirm target `MINIO_BUCKET`, endpoint (`MINIO_ENDPOINT`), TLS (`MINIO_SECURE`), and read/write credentials for picking up `docusign/{table}/glynac_organization_id={org_id}/processing_date={YYYY-MM-DD}/{table}.parquet`.
