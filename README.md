# DocuSign Master Service

A FastAPI microservice that extracts envelope, recipient, document, and template data from the DocuSign eSignature REST API v2.1 on demand, normalizes nested objects into typed flat tables (`envelopes`, `recipients`, `documents`, `templates`), writes them as Parquet (or JSON), and uploads them to MinIO.

A separate **Coordinator** system triggers and monitors runs via HMAC-SHA256 signed HTTP requests. This service intentionally does **not** schedule runs, perform deduplication/change detection, or mask/redact PII.

---

## 1. Architecture

```text
+-----------------------+        HMAC-SHA256 Signed HTTP        +------------------------------+
|  Coordinator Service  | ------------------------------------> |  DocuSign Master Service     |
|  (or Engineer GETs)   |   X-DS-Signature, X-DS-Timestamp,     |  (FastAPI + Async SQLAlchemy)|
+-----------------------+   X-DS-Client-ID, X-DS-Nonce          +--------------+---------------+
                                                                               |
         +---------------------------------+-----------------------------------+
         |                                 |                                   |
         v                                 v                                   v
+-----------------+               +------------------+                +------------------+
| DocuSign OAuth  |               | PostgreSQL       |                | Local Staging    |
| & eSignature    |               | - jobs           |                | data/{scan_id}/  |
| REST API v2.1   |               | - job_checkpoints|                |  envelopes/      |
| (429 + retry)   |               | - audit_logs     |                |  details/        |
+-----------------+               | - failed_ext...  |                |  templates/      |
                                  +------------------+                |  normalized/     |
                                                                      +--------+---------+
                                                                               |
                                                                               v
                                                                      +------------------+
                                                                      | MinIO (Parquet)  |
                                                                      | docusign/{table}/|
                                                                      +------------------+
```

---

## 2. Prerequisites

- Python 3.11+ (tested on Windows Python 3.14.2; Docker image uses `python:3.11-slim`)
- Docker & Docker Compose (for containerized Postgres + MinIO + migrations + app)
- A DocuSign Developer Sandbox account ([https://developers.docusign.com/](https://developers.docusign.com/)) for live extraction

---

## 3. Obtaining DocuSign Sandbox Credentials (JWT Grant)

1. Sign up for a free **DocuSign Developer** account at [https://developers.docusign.com/](https://developers.docusign.com/).
2. Log into DocuSign Admin (**Settings -> Apps and Keys**).
3. Copy your **User ID** (API Username GUID) -> set `DOCUSIGN_USER_ID` in `.env`.
4. Click **Add App and Integration Key** and copy the **Integration Key** (Client ID GUID) -> set `DOCUSIGN_INTEGRATION_KEY` in `.env`.
5. Under **Service Integration -> RSA Keypairs**, click **Generate RSA**, save the private key to `./keys/docusign_private.pem`, and set `DOCUSIGN_PRIVATE_KEY_PATH=./keys/docusign_private.pem` (or inline it as `DOCUSIGN_PRIVATE_KEY` with `\n`-escaped newlines).
6. Under **Additional settings -> Redirect URIs**, add `https://www.docusign.com` and save the app.
7. Grant **one-time JWT consent** for `signature impersonation` by opening this URL in your browser (replace `<INTEGRATION_KEY>`):
   ```text
   https://account-d.docusign.com/oauth/auth?response_type=code&scope=signature%20impersonation&client_id=<INTEGRATION_KEY>&redirect_uri=https%3A%2F%2Fwww.docusign.com
   ```
   Log in and click **Allow Access**.
8. Set `DOCUSIGN_AUTH_SERVER=account-d.docusign.com` for Sandbox (`account.docusign.com` for Production).

---

## 4. Generating HMAC Secrets & Fernet Encryption Key

Run these commands to populate `.env`:

```powershell
# Coordinator HMAC secret (GET / POST / DELETE)
python -c "import secrets; print(secrets.token_hex(32))"

# Engineer read-only HMAC secret (GET only)
python -c "import secrets; print(secrets.token_hex(32))"

# Fernet key (encrypts per-scan credentials at rest if passed per request)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## 5. Running the Service

### Option A: With Docker Compose (Recommended)

```powershell
Copy-Item .env.example .env
# Edit .env with your Postgres, MinIO, HMAC, Fernet, and DocuSign values
docker compose up --build -d
```

Compose starts:
1. `postgres` (with `pg_isready` healthcheck)
2. `minio` (ports `9000` API, `9001` Console)
3. `migrate` (one-shot `alembic upgrade head` waiting on `postgres` healthy)
4. `app` (FastAPI on `http://localhost:8000` with healthcheck on `GET /api/health`)

On Windows PowerShell you can use `.\scripts\dev.ps1`:
```powershell
.\scripts\dev.ps1 up
.\scripts\dev.ps1 logs
.\scripts\dev.ps1 down
```

### Option B: Without Docker (Local Python)

Ensure PostgreSQL and MinIO are running and `.env` points to them (`localhost:5432` and `localhost:9000`), then:

```powershell
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Or using `.\scripts\dev.ps1` / `Makefile`:
- `.\scripts\dev.ps1 migrate` (`make migrate`)
- `.\scripts\dev.ps1 test` (`make test`)
- `.\scripts\dev.ps1 lint` (`make lint`)
- `.\scripts\dev.ps1 smoke` (`make smoke`)

---

## 6. Request Signing & `scripts/sign_request.py`

All endpoints under `/api` except `/api/health` and `/api/stats` require 4 HMAC headers:
- `X-DS-Signature`: lowercase hex HMAC-SHA256 of canonical string
- `X-DS-Timestamp`: Unix epoch seconds (must be within `±HMAC_SIGNATURE_MAX_AGE` seconds)
- `X-DS-Client-ID`: client ID registered in `HMAC_CLIENT_CONFIG` (unregistered clients get `401 unknown_client`)
- `X-DS-Nonce`: unique nonce per request (replays within the window get `401 replay`; expired nonces are pruned from the in-memory TTL store — multi-instance deployments require a shared store)

**Canonical string:**
```text
METHOD\nPATH\nTIMESTAMP\nNONCE\nSHA256(BODY)
```
> **Coordinator team confirmation note:** By default `HMAC_INCLUDE_QUERY_STRING=false`, so `PATH` is the URL path **without** the query string (e.g., `/api/scan/list`). Set `HMAC_INCLUDE_QUERY_STRING=true` if the Coordinator signs `path?query`. Both the server middleware, `sign_hmac_headers`, and `scripts/sign_request.py` follow this flag identically.

### Using `scripts/sign_request.py` (reads `.env` automatically)

```powershell
# GET request
python scripts/sign_request.py GET /api/scan/list

# POST with JSON file (recommended in PowerShell to avoid quoting issues)
'{"organization_id":"org_123","date_range_from":"2026-01-01T00:00:00Z"}' | Set-Content payload.json -Encoding utf8
python scripts/sign_request.py POST /api/scan/start --body-file payload.json

# POST with inline JSON in PowerShell (wrap JSON in single quotes and escape inner quotes if needed)
python scripts/sign_request.py POST /api/scan/start '{\"organization_id\":\"org_123\",\"date_range_from\":\"2026-01-01T00:00:00Z\"}'
```

### Python Signing Example

```python
import hashlib, hmac, time, uuid, httpx

SECRET = "your-coordinator-hmac-secret"
CLIENT_ID = "coordinator-1"
METHOD = "POST"
PATH = "/api/scan/start"
BODY = b'{"organization_id":"org_123","date_range_from":"2026-01-01T00:00:00Z"}'

ts = str(int(time.time()))
nonce = uuid.uuid4().hex
canonical = f"{METHOD}\n{PATH}\n{ts}\n{nonce}\n{hashlib.sha256(BODY).hexdigest()}"
sig = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()

resp = httpx.post(
    f"http://localhost:8000{PATH}",
    content=BODY,
    headers={
        "Content-Type": "application/json",
        "X-DS-Signature": sig,
        "X-DS-Timestamp": ts,
        "X-DS-Client-ID": CLIENT_ID,
        "X-DS-Nonce": nonce,
    },
)
print(resp.status_code, resp.text)
```

---

## 7. API Endpoints

| Router | Method & Path | Auth Role | Description |
|---|---|---|---|
| Public | `GET /api/health` | None | Checks DB + MinIO reachability (`503` if either down) |
| Public | `GET /api/stats` | None | Job counts by status + DLQ count |
| Credentials | `POST /api/validate-credentials` | Coordinator | Token grant + `/oauth/userinfo` check (creates no job) |
| Scan | `POST /api/scan/start` | Coordinator | Creates job & starts background extraction (`202`) |
| Scan | `GET /api/scan/list` | Coord / Eng | Paginated scan list (`organization_id`, `page`, `page_size`) |
| Scan | `GET /api/scan/statistics` | Coord / Eng | Aggregate job counts by status |
| Scan | `GET /api/scan/{scan_id}/status` | Coord / Eng | Current status, counts, timestamps, latest checkpoint |
| Scan | `POST /api/scan/{scan_id}/cancel` | Coordinator | Requests clean cancellation |
| Scan | `POST /api/scan/{scan_id}/resume` | Coordinator | Resumes `FAILED`/`CANCELLED`/`CRASHED` job (`202`) |
| Scan | `DELETE /api/scan/{scan_id}/remove` | Coordinator | Deletes non-active job & local files (`409` if active) |
| Normalization | `GET /api/normalization/supported-objects` | Coord / Eng | Static catalog of DocuSign objects & output tables |
| Normalization | `POST /api/normalization/{scan_id}/normalize` | Coordinator | Normalizes raw files, writes Parquet/JSON, uploads to MinIO |
| Normalization | `GET /api/normalization/{scan_id}/tables` | Coord / Eng | Lists normalized output tables for a scan |
| Maintenance | `POST /api/maintenance/cleanup` | Coordinator | Deletes terminal jobs & files older than `days_old` |
| Maintenance | `POST /api/maintenance/detect-crashed` | Coordinator | Flags stale-heartbeat in-progress jobs as `CRASHED` |
| Audit | `GET /api/audit/logs` | Coord / Eng | Filtered & paginated audit trail |
| Audit | `GET /api/audit/stats` | Coord / Eng | Rolling-window audit aggregates (`window_minutes`) |

---

## 8. Job Lifecycle, Resilience & Storage Layout

### State Machine & Startup Recovery
```text
PENDING -> FETCHING_ENVELOPES -> FETCHING_DETAILS -> NORMALIZING -> UPLOADING_TO_MINIO -> COMPLETED
Side states: FAILED, CANCELLED, CRASHED
```
- Invalid transitions (e.g., `COMPLETED -> FETCHING_ENVELOPES`) are rejected with `InvalidStateTransitionError`.
- A background heartbeat task runs every `HEARTBEAT_INTERVAL_SECONDS` (default `30s`) for the full duration of a scan so jobs sleeping on HTTP `429` are not marked crashed, and stops cleanly when the scan exits.
- On startup, `ExtractionService.recover_on_startup()` marks abandoned in-progress jobs as **`CRASHED`** by default (`AUTO_RESUME_CRASHED_ON_STARTUP=false`), or auto-resumes them if `AUTO_RESUME_CRASHED_ON_STARTUP=true`.

### Rate Limiting, Retries & DLQ
- **HTTP 429**: Intercepted first by `handle_rate_limit_response` — sleeps for `Retry-After` (or `DOCUSIGN_DEFAULT_RETRY_AFTER_SECONDS`) and retries without consuming the generic retry budget (up to `DOCUSIGN_MAX_RETRIES_ON_429`).
- **Transient failures** (timeouts, connection errors, `500/502/503/504`): Retried via `retry_call` with `EXTERNAL_CALL_MAX_RETRIES`, `EXTERNAL_CALL_RETRY_DELAYS`, and `EXTERNAL_CALL_JITTER`.
- **Dead-Letter Queue**: Exhausted DocuSign or MinIO calls persist a scrubbed, size-capped (`DLQ_PAYLOAD_MAX_BYTES`) record into `failed_external_calls`.

### Local Raw Staging & MinIO Parquet Layout
- Local atomic staging (temp file + `fsync` + `os.replace`):
  - `data/{scan_id}/envelopes/page_0001.json`
  - `data/{scan_id}/details/{envelope_id}.json` (combined recipients + documents)
  - `data/{scan_id}/templates/page_0001.json`
  - `data/{scan_id}/normalized/{table_name}.parquet`
- MinIO canonical upload path:
  `docusign/{table_name}/glynac_organization_id={org_id}/processing_date={YYYY-MM-DD}/{table_name}.parquet`
- Explicit `pyarrow` schemas ensure empty and populated tables share consistent types (`UTC` timestamps, `int64` integers, `bool`, `string`, real nulls):
  - **`envelopes`**: `envelope_id`, `status`, `email_subject`, `created_date_time`, `sent_date_time`, `completed_date_time`, `status_changed_date_time`, `sender_user_id`, `sender_email`, `sender_name`, `custom_fields` (JSON string)
  - **`recipients`**: `envelope_id`, `recipient_id`, `recipient_type`, `name`, `email`, `role_name`, `routing_order`, `status`, `sent_date_time`, `delivered_date_time`, `signed_date_time`, `declined_date_time`
  - **`documents`**: `envelope_id`, `document_id`, `name`, `type`, `order`, `pages` (JSON string; metadata only)
  - **`templates`**: `template_id`, `name`, `description`, `shared`, `created`, `last_modified`, `owner_user_id`, `owner_email`, `owner_name`, `page_count` (no `envelope_id` foreign key; templates are account-level definitions)
- Local scan files are removed **only** after a successful MinIO upload (retained on failure for retries).

---

## 9. Running Tests & Linters

```powershell
# Full pytest suite with coverage
python -m pytest --cov=app --cov-report=term-missing -v

# Linter & type check
python -m ruff check .
python -m mypy app
```

---

## 10. Before You Run the Smoke Scripts

1. Run the preflight check from the repository root:
   ```powershell
   python scripts/preflight.py
   ```
2. Fix every `PROBLEM` line reported (`.env`, GUIDs, ≥32-char HMAC secrets, RSA private key PEM, `account-d.docusign.com`).
3. Add `https://www.docusign.com` as a Redirect URI on your DocuSign sandbox app, open the one-time consent URL printed by `preflight.py`, and click **Allow Access**.
4. Create at least one test envelope in your DocuSign Developer Sandbox so the last-30-days query returns data.
5. Run the Phase 2 smoke test (DocuSign auth + 1 page of envelopes):
   ```powershell
   python scripts/smoke_phase2.py
   ```
6. For the full end-to-end smoke test (`scripts/smoke_phase4.py`), ensure MinIO is also running (e.g., `docker compose up -d minio`), then run:
   ```powershell
   python scripts/smoke_phase4.py
   ```

---

## 11. CI

GitHub Actions ([.github/workflows/docker-smoke.yml](file:///C:/Users/jaswa/Downloads/Docu%20sign%20master%20service/.github/workflows/docker-smoke.yml)) runs on every `push` and `pull_request` with two jobs on `ubuntu-latest`:
- **`tests`**: Creates a clean Python 3.12 virtualenv, installs only `requirements.txt`, imports `app.main`, and runs `python -m pytest -q`.
- **`docker`**: Generates throwaway `.env` values, builds the image (`docker compose build --no-cache`), boots `postgres`, `minio`, `migrate`, and `app` (`docker compose up -d --wait --wait-timeout 240`), verifies `GET /api/health` reports `checks.database == "ok"` and `checks.minio == "ok"`, verifies unsigned `GET /api/scan/list` returns `401`, and tears down the stack.

---

## 12. Troubleshooting

- **`consent_required` from DocuSign OAuth**: Open the one-time consent URL from Section 3 in your browser logged in as `DOCUSIGN_USER_ID` and click **Allow Access**.
- **`401` from HMAC (`invalid_signature`, `unknown_client`, `expired_timestamp`, `replay`)**:
  - Verify `X-DS-Client-ID` is listed in `HMAC_CLIENT_CONFIG`.
  - Verify system clock skew is within `HMAC_SIGNATURE_MAX_AGE` seconds (Unix epoch timestamp).
  - Verify whether `HMAC_INCLUDE_QUERY_STRING` matches how the caller constructs `PATH`.
  - Ensure a fresh `X-DS-Nonce` is generated per request.
- **Database hostname errors (`postgres` vs `localhost`)**: Inside Docker Compose use `@postgres:5432`; when running locally on the host use `@localhost:5432` in `DATABASE_URL`.
- **PowerShell JSON quoting**: PowerShell strips unescaped double quotes when passing JSON strings to Python CLI args. Use `--body-file payload.json` with `scripts/sign_request.py` to avoid quoting issues completely.
- **`ModuleNotFoundError: greenlet` / SQLAlchemy asyncio**: Async SQLAlchemy requires `greenlet`. Ensure you install via `python -m pip install -r requirements.txt` (which specifies `sqlalchemy[asyncio]>=2.0.35` and `greenlet>=3.0`).
- **MinIO shows unhealthy in `docker-compose ps`**: Recent MinIO images do not include `curl`. Ensure `docker-compose.yml` uses the pinned `minio/minio:RELEASE.2024-11-07T00-52-20Z` image with `["CMD", "mc", "ready", "local"]` as the healthcheck command, and verify `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` are set in `.env`.
