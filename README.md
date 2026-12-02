# DocuSign Master Service

A FastAPI microservice that extracts envelope, recipient, document, and template data from the DocuSign eSignature REST API v2.1 on demand, normalizes nested objects into flat relational tables (`envelopes`, `recipients`, `documents`, `templates`), writes them as Parquet (or JSON), and uploads them to MinIO.

A separate **Coordinator** service drives extraction via HMAC-SHA256 signed HTTP requests. This service intentionally does **not** schedule runs, perform deduplication/change detection, or mask/redact PII.

---

## 1. Architecture & Layout

```text
app/
  main.py                  # FastAPI entrypoint + lifespan startup crash recovery
  config.py                # Pydantic BaseSettings + staging/prod fail-fast validation
  db.py                    # Async SQLAlchemy 2.x engine + session dependency
  dependencies.py          # Dependency injection providers
  logging_config.py        # Structured JSON logging with secret redaction
  models/                  # Job, JobCheckpoint, AuditLog, FailedExternalCall
  schemas/                 # Pydantic request/response schemas
  routers/                 # scan, normalization, maintenance, credentials, health, audit
  services/                # JobService, ExtractionService, NormalizationService, AuditService
  clients/                 # DocuSignAuthClient, DocuSignAPIClient, MinIOClient
  normalizers/             # EnvelopeNormalizer, RecipientNormalizer, DocumentNormalizer, TemplateNormalizer
  resilience/              # rate_limiter.py (429), retry.py (transient), dlq.py (scrubbed DLQ)
  security/hmac_auth.py    # Dual-key HMAC-SHA256 dependency, timestamp check, nonce replay protection
  utils/                   # deep_serialize, calculate_duration, build_pagination_info, Encrypter
alembic/                   # Database migrations
scripts/sign_request.py    # CLI helper for sending HMAC-signed requests
tests/                     # Mocked pytest suite covering Phases 1-5
```

---

## 2. Obtaining DocuSign Sandbox Credentials (JWT Grant)

To connect to a real DocuSign Developer Sandbox account:

1. **Create a free Developer account** at [https://developers.docusign.com/](https://developers.docusign.com/).
2. In DocuSign Admin, open **Settings -> Apps and Keys** (sandbox auth server is `account-d.docusign.com`).
3. **Copy your User ID** (labeled *User ID* / *API Username* — a UUID) -> set as `DOCUSIGN_USER_ID`.
4. **Create an App and Integration Key**:
   - Click **Add App and Integration Key**, name it (e.g., `docusign-master-service`).
   - Copy the **Integration Key** (UUID) -> set as `DOCUSIGN_INTEGRATION_KEY`.
5. **Generate an RSA Keypair**:
   - Under **Service Integration -> RSA Keypairs**, click **Generate RSA**.
   - Save the private key PEM into `./keys/docusign_private.pem` (or set `DOCUSIGN_PRIVATE_KEY` with `\n`-escaped newlines) -> set `DOCUSIGN_PRIVATE_KEY_PATH=./keys/docusign_private.pem`.
6. **Add a Redirect URI** (required once for consent), e.g. `https://localhost/callback`, and save the app.
7. **Grant one-time JWT Consent** for the `signature impersonation` scope by opening this URL in your browser (replace `<INTEGRATION_KEY>` and `<REDIRECT_URI>`):
   ```text
   https://account-d.docusign.com/oauth/auth?response_type=code&scope=signature%20impersonation&client_id=<INTEGRATION_KEY>&redirect_uri=<REDIRECT_URI>
   ```
   Log in and click **Allow Access**. You only need to do this once per user/integration key.
8. Set `DOCUSIGN_AUTH_SERVER=account-d.docusign.com` for Sandbox (or `account.docusign.com` for Production).

---

## 3. Generating HMAC & Encryption Secrets

Generate cryptographically random secrets for `.env`:

```bash
# Coordinator HMAC secret (GET/POST/DELETE)
python -c "import secrets; print(secrets.token_hex(32))"

# Engineer read-only HMAC secret (GET only)
python -c "import secrets; print(secrets.token_hex(32))"

# Fernet encryption key (for encrypting per-job credentials at rest)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## 4. Setup & Running

### Option A: Docker Compose (App + PostgreSQL + MinIO)

```bash
cp .env.example .env
# Edit .env with your DocuSign, HMAC, MinIO, and Postgres settings
docker compose up --build -d
```

The container automatically runs `alembic upgrade head` on startup and exposes the API on `http://localhost:8000`.
Docker Compose configures a healthcheck against `GET /api/health` (verifying both PostgreSQL and MinIO connectivity). MinIO Console is available on `http://localhost:9001`.

### Option B: Local Development

```bash
python -m pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Or via `Makefile`:
```bash
make install
make migrate
make run
```

---

## 5. Running Tests

All external HTTP calls to DocuSign are mocked with `respx`, MinIO SDK calls are mocked, and tests run against an isolated SQLite database:

```bash
python -m pytest -v
```

---

## 6. HMAC Request Signing & Examples

Every endpoint under `/api` **except** `/api/health` and `/api/stats` requires:
- `X-DS-Signature`: lowercase hex HMAC-SHA256 over `METHOD\nPATH\nTIMESTAMP\nNONCE\nSHA256(BODY)`
- `X-DS-Timestamp`: Unix epoch seconds (must be within `HMAC_SIGNATURE_MAX_AGE` seconds)
- `X-DS-Client-ID`: caller identifier (e.g., `coordinator-1`)
- `X-DS-Nonce`: unique per-request nonce (replays within the freshness window return `401`)

### Python Example (using `scripts/sign_request.py`)

```bash
python scripts/sign_request.py \
  --method POST \
  --path /api/scan/start \
  --client-id coordinator-1 \
  --secret "$HMAC_SECRET_KEY_CORE" \
  --body '{"organization_id":"org_123","date_range_from":"2026-01-01T00:00:00Z"}'
```

### Signed `curl` Example

```bash
BODY='{"organization_id":"org_123","date_range_from":"2026-01-01T00:00:00Z"}'
TS=$(date +%s)
NONCE=$(python3 -c "import uuid; print(uuid.uuid4().hex)")
BODY_HASH=$(printf '%s' "$BODY" | sha256sum | awk '{print $1}')
CANONICAL=$(printf 'POST\n/api/scan/start\n%s\n%s\n%s' "$TS" "$NONCE" "$BODY_HASH")
SIG=$(printf '%s' "$CANONICAL" | openssl dgst -sha256 -hmac "$HMAC_SECRET_KEY_CORE" | awk '{print $2}')

curl -X POST "http://localhost:8000/api/scan/start" \
  -H "Content-Type: application/json" \
  -H "X-DS-Signature: $SIG" \
  -H "X-DS-Timestamp: $TS" \
  -H "X-DS-Client-ID: coordinator-1" \
  -H "X-DS-Nonce: $NONCE" \
  -d "$BODY"
```

---

## 7. API Endpoints Summary

- **Public**:
  - `GET /api/health` — DB & MinIO readiness probe
  - `GET /api/stats` — job counts by status & DLQ count
- **Credentials**:
  - `POST /api/validate-credentials` — JWT token grant + `/oauth/userinfo` check without creating a job
- **Scan (`/api/scan`)**:
  - `POST /api/scan/start` — starts background extraction, returns `202`
  - `GET /api/scan/{scan_id}/status` — job status & latest checkpoint
  - `POST /api/scan/{scan_id}/cancel` — cancels active scan
  - `POST /api/scan/{scan_id}/resume` — resumes `FAILED` / `CANCELLED` / `CRASHED` scan from checkpoint (`202`)
  - `GET /api/scan/list` — paginated scan listing (`organization_id`, `page`, `page_size`)
  - `GET /api/scan/statistics` — aggregate counts by status
  - `DELETE /api/scan/{scan_id}/remove` — deletes non-active job & local files (`409` while active)
- **Normalization (`/api/normalization`)**:
  - `POST /api/normalization/{scan_id}/normalize` — normalizes raw files, saves `parquet`/`json`, uploads to MinIO
  - `GET /api/normalization/{scan_id}/tables` — lists normalized tables for a scan
  - `GET /api/normalization/supported-objects` — static catalog of supported DocuSign tables
- **Maintenance (`/api/maintenance`)**:
  - `POST /api/maintenance/cleanup` — deletes jobs & files older than `days_old`
  - `POST /api/maintenance/detect-crashed` — marks stale-heartbeat active jobs as `CRASHED`
- **Audit (`/api/audit`)**:
  - `GET /api/audit/logs` — filtered, paginated audit log query
  - `GET /api/audit/stats` — rolling-window audit aggregates

---

## 8. Design Choices & Ambiguity Resolutions

1. **Normalization endpoint path**: `DESIGN.md` §6 lists `/normalize/{id}` as an example while §10.3 specifies `/api/normalization/{scan_id}/normalize`. Implemented the §10.3 router paths (`/api/normalization/{scan_id}/normalize`, `/tables`, `/supported-objects`).
2. **Template foreign key & nested field conventions**: Every normalizer includes `envelope_id`. `TemplateNormalizer` emits an `envelope_id` column (populated if present on a template record, otherwise `None`). `EnvelopeNormalizer` flattens `customFields` into a JSON string in the `custom_fields` column (rather than a separate table), and `DocumentNormalizer` stores `pages` metadata as a JSON string without downloading binary document contents.
3. **Per-scan credentials & resume**: `JobService.create_job` strips credentials from `request_config` and only stores `encrypted_credentials` (Fernet-encrypted) when per-scan credentials are passed, so `resume_scan` can resume without storing plaintext secrets.
4. **Startup crash recovery**: On startup, `ExtractionService.recover_on_startup()` marks abandoned in-progress jobs as `CRASHED` by default (`AUTO_RESUME_CRASHED_ON_STARTUP=false`), or automatically resumes them if `AUTO_RESUME_CRASHED_ON_STARTUP=true`.
5. **Local cleanup + table listing**: After a successful `normalize_scan(..., upload_to_minio=True)`, local raw and staging directories are deleted, while table metadata (`_tables`) is preserved on `Job.entity_record_counts` so `GET /api/normalization/{scan_id}/tables` continues to report table counts and MinIO object keys.
6. **Async SQLAlchemy & MinIO offloading**: Uses `asyncpg` (or `aiosqlite` in tests) for non-blocking database I/O and `asyncio.to_thread` for synchronous MinIO SDK calls, Parquet serialization, and local disk I/O.
