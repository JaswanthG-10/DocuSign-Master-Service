"""Top-level extraction orchestrator with background execution, atomic disk paging, and resume."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.clients.docusign_api import DocuSignAPIClient
from app.clients.docusign_auth import DocuSignAuthClient
from app.config import Settings, get_settings
from app.models.job import ACTIVE_JOB_STATUSES, CheckpointStage, Job, JobStatus
from app.schemas.credentials import DocuSignCredentials
from app.schemas.scan import ScanStartRequest
from app.services.job_service import JobService

if TYPE_CHECKING:
    from app.services.normalization_service import NormalizationService

logger = logging.getLogger(__name__)


class ScanConflictError(Exception):
    """Raised when an operation conflicts with the current job state."""


class ScanNotFoundError(Exception):
    """Raised when a requested scan_id does not exist."""


def _write_json_atomic_sync(path: Path, data: Any) -> None:
    """Atomically write JSON to disk via a temp file in the target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, default=str)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _read_json_sync(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class ExtractionService:
    """Orchestrates async background DocuSign extraction, checkpointing, and resume."""

    def __init__(
        self,
        settings: Settings | None = None,
        job_service: JobService | None = None,
        auth_client: DocuSignAuthClient | None = None,
        api_client: DocuSignAPIClient | None = None,
        normalization_service: NormalizationService | None = None,
        detail_checkpoint_batch_size: int | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._job_service = job_service or JobService(settings=self._settings)
        self._auth_client = auth_client or DocuSignAuthClient(settings=self._settings)
        self._api_client = api_client or DocuSignAPIClient(
            settings=self._settings, auth_client=self._auth_client
        )
        self._normalization_service = normalization_service
        self._detail_checkpoint_batch_size = (
            detail_checkpoint_batch_size
            if detail_checkpoint_batch_size is not None
            else self._settings.DETAIL_CHECKPOINT_BATCH_SIZE
        )
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_flags: set[str] = set()

    def set_normalization_service(self, service: NormalizationService) -> None:
        """Attach NormalizationService after construction if needed."""
        self._normalization_service = service

    def _scan_dir(self, scan_id: str) -> Path:
        return Path(self._settings.DATA_DIR) / scan_id

    def _raw_envelopes_dir(self, scan_id: str) -> Path:
        return self._scan_dir(scan_id) / "envelopes"

    def _raw_details_dir(self, scan_id: str) -> Path:
        return self._scan_dir(scan_id) / "details"

    def _raw_templates_dir(self, scan_id: str) -> Path:
        return self._scan_dir(scan_id) / "templates"

    async def _is_cancelled(self, scan_id: str) -> bool:
        if scan_id in self._cancel_flags:
            return True
        job = await self._job_service.get_job(scan_id)
        return job is not None and job.status == JobStatus.CANCELLED.value

    def _launch_background_task(
        self,
        scan_id: str,
        credentials: DocuSignCredentials | None,
        resume: bool = False,
    ) -> asyncio.Task[None]:
        self._cancel_flags.discard(scan_id)
        task = asyncio.create_task(
            self._execute_scan(scan_id=scan_id, credentials=credentials, resume=resume),
            name=f"docusign-scan-{scan_id}",
        )
        self._active_tasks[scan_id] = task
        task.add_done_callback(lambda _t: self._active_tasks.pop(scan_id, None))
        return task

    async def start_scan(self, request: ScanStartRequest) -> Job:
        """Create job record, launch background extraction task, and return immediately."""
        scan_id = str(uuid.uuid4())
        request_config = request.model_dump(exclude={"credentials"}, mode="json")
        job = await self._job_service.create_job(
            scan_id=scan_id,
            organization_id=request.organization_id,
            date_range_from=request.date_range_from,
            date_range_to=request.date_range_to,
            request_config=request_config,
            credentials=request.credentials,
        )
        self._launch_background_task(scan_id, credentials=request.credentials, resume=False)
        return job

    async def resume_scan(
        self, scan_id: str, credentials: DocuSignCredentials | None = None
    ) -> Job:
        """Resume a FAILED, CANCELLED, or CRASHED scan from its last saved checkpoint."""
        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")
        if job.status in ACTIVE_JOB_STATUSES:
            raise ScanConflictError(f"Scan '{scan_id}' is already active (status={job.status}).")
        if job.status == JobStatus.COMPLETED.value:
            raise ScanConflictError(f"Scan '{scan_id}' is already COMPLETED.")

        resolved_creds = credentials or self._job_service.decrypt_credentials(
            job.encrypted_credentials
        )
        updated = await self._job_service.update_job_status(scan_id, JobStatus.PENDING)
        self._launch_background_task(scan_id, credentials=resolved_creds, resume=True)
        return updated or job

    async def cancel_scan(self, scan_id: str) -> Job:
        """Request cancellation of a scan job."""
        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")
        if job.status in {
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        }:
            return job
        self._cancel_flags.add(scan_id)
        updated = await self._job_service.cancel_job(scan_id)
        return updated or job

    async def get_scan_status(self, scan_id: str) -> Job:
        """Return Job with checkpoints or raise ScanNotFoundError."""
        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")
        return job

    async def get_scan_statistics(self) -> dict[str, Any]:
        """Return aggregate job statistics."""
        return await self._job_service.get_statistics()

    async def remove_scan(self, scan_id: str) -> None:
        """Delete a non-active scan job and its local files."""
        deleted, reason = await self._job_service.delete_job(scan_id)
        if not deleted:
            if reason == "not_found":
                raise ScanNotFoundError(f"Scan '{scan_id}' not found.")
            raise ScanConflictError(f"Cannot remove scan '{scan_id}' while it is active.")

    async def recover_on_startup(self) -> list[str]:
        """Detect in-progress jobs left over from a prior process crash on startup."""
        if self._settings.AUTO_RESUME_CRASHED_ON_STARTUP:
            crashed_ids = await self._job_service.mark_abandoned_jobs_on_startup()
            for scan_id in crashed_ids:
                try:
                    await self.resume_scan(scan_id)
                except Exception as exc:
                    logger.warning("Auto-resume failed for %s: %s", scan_id, exc)
            return crashed_ids
        return await self._job_service.mark_abandoned_jobs_on_startup()

    async def wait_for_task(self, scan_id: str) -> None:
        """Await an active background scan task if running (useful in tests/shutdown)."""
        task = self._active_tasks.get(scan_id)
        if task is not None:
            await task

    async def _load_all_envelope_ids(self, scan_id: str) -> list[str]:
        """Load envelope IDs in order from raw envelope page files on disk."""
        env_dir = self._raw_envelopes_dir(scan_id)
        if not env_dir.exists():
            return []

        def _read_ids() -> list[str]:
            ids: list[str] = []
            seen: set[str] = set()
            for page_file in sorted(env_dir.glob("page_*.json")):
                records = _read_json_sync(page_file)
                for rec in records:
                    eid = rec.get("envelopeId") or rec.get("envelope_id")
                    if eid and eid not in seen:
                        seen.add(eid)
                        ids.append(str(eid))
            return ids

        return await asyncio.to_thread(_read_ids)

    async def _heartbeat_loop(
        self,
        scan_id: str,
        stop_event: asyncio.Event,
        interval_seconds: float,
    ) -> None:
        """Periodically refresh job heartbeat independently of page/item progress."""
        interval = max(0.01, float(interval_seconds))
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass
            if stop_event.is_set():
                break
            try:
                await self._job_service.update_heartbeat(scan_id)
            except Exception as exc:
                logger.warning("Background heartbeat update failed for %s: %s", scan_id, exc)

    async def _execute_scan(
        self,
        scan_id: str,
        credentials: DocuSignCredentials | None = None,
        resume: bool = False,
    ) -> None:
        """Background extraction pipeline: auth -> envelopes -> details -> templates -> normalize/upload."""
        hb_stop = asyncio.Event()
        hb_task: asyncio.Task[None] | None = None
        try:
            job = await self._job_service.get_job(scan_id)
            if job is None:
                return

            await self._job_service.mark_started(scan_id)

            hb_task = asyncio.create_task(
                self._heartbeat_loop(
                    scan_id=scan_id,
                    stop_event=hb_stop,
                    interval_seconds=self._settings.HEARTBEAT_INTERVAL_SECONDS,
                ),
                name=f"docusign-heartbeat-{scan_id}",
            )

            creds = credentials or self._job_service.decrypt_credentials(
                job.encrypted_credentials
            )
            config = job.request_config or {}
            include_templates = bool(config.get("include_templates", True))
            auto_normalize = bool(config.get("auto_normalize", True))
            upload_to_minio = bool(config.get("upload_to_minio", True))
            output_format = str(config.get("output_format", "parquet"))

            # 1. Authenticate & resolve base URL once per run
            auth_server = (
                (creds.auth_server if creds and creds.auth_server else None)
                or self._settings.DOCUSIGN_AUTH_SERVER
            )
            account_id = creds.account_id if creds else None
            access_token = await self._auth_client.get_access_token(creds)
            account_info = await self._auth_client.resolve_account_base_url(
                access_token=access_token,
                auth_server=auth_server,
                account_id=account_id,
            )
            api_base_url = account_info.api_base_url

            if await self._is_cancelled(scan_id):
                await self._job_service.cancel_job(scan_id)
                return

            # 2. FETCHING_ENVELOPES
            await self._job_service.update_job_status(scan_id, JobStatus.FETCHING_ENVELOPES)
            env_cp = (
                await self._job_service.get_stage_checkpoint(scan_id, CheckpointStage.ENVELOPES.value)
                if resume
                else None
            )
            env_cp_data = (env_cp.checkpoint_data or {}) if env_cp else {}
            env_done = bool(env_cp_data.get("completed", False))
            page_index = int(env_cp_data.get("page_index", 0))
            next_uri: str | None = env_cp_data.get("next_uri")
            start_pos = int(env_cp.cursor_position) if (env_cp and env_cp.cursor_position) else 0
            total_envelopes = int(env_cp.records_processed) if env_cp else 0

            while not env_done:
                if await self._is_cancelled(scan_id):
                    await self._job_service.cancel_job(scan_id)
                    return

                page = await self._api_client.list_envelopes(
                    from_date=job.date_range_from,
                    to_date=job.date_range_to,
                    start_position=start_pos,
                    next_uri=next_uri,
                    api_base_url=api_base_url,
                    access_token=access_token,
                    credentials=creds,
                    organization_id=job.organization_id,
                    scan_id=scan_id,
                )
                page_index += 1
                page_path = self._raw_envelopes_dir(scan_id) / f"page_{page_index:04d}.json"
                await asyncio.to_thread(_write_json_atomic_sync, page_path, page.envelopes)

                total_envelopes += len(page.envelopes)
                next_uri = page.next_uri
                env_done = page.next_position is None
                start_pos = page.next_position if page.next_position is not None else 0

                await self._job_service.save_checkpoint(
                    scan_id=scan_id,
                    stage=CheckpointStage.ENVELOPES.value,
                    cursor_position=None if env_done else str(start_pos),
                    records_processed=total_envelopes,
                    checkpoint_data={
                        "page_index": page_index,
                        "next_uri": next_uri,
                        "completed": env_done,
                    },
                )
                await self._job_service.update_heartbeat(scan_id)

            if await self._is_cancelled(scan_id):
                await self._job_service.cancel_job(scan_id)
                return

            # 3. FETCHING_DETAILS (recipients & documents per envelope, batched checkpoints)
            await self._job_service.update_job_status(scan_id, JobStatus.FETCHING_DETAILS)
            envelope_ids = await self._load_all_envelope_ids(scan_id)

            details_cp = (
                await self._job_service.get_stage_checkpoint(scan_id, CheckpointStage.DETAILS.value)
                if resume
                else None
            )
            details_cp_data = (details_cp.checkpoint_data or {}) if details_cp else {}
            completed_env_ids: list[str] = list(details_cp_data.get("completed_envelope_ids", []))
            completed_set = set(completed_env_ids)

            recipients_count = int(details_cp_data.get("recipients_count", 0))
            documents_count = int(details_cp_data.get("documents_count", 0))
            batch_size = max(1, self._detail_checkpoint_batch_size)
            since_last_checkpoint = 0

            async def _flush_details_checkpoint(final: bool = False) -> None:
                await self._job_service.save_checkpoint(
                    scan_id=scan_id,
                    stage=CheckpointStage.DETAILS.value,
                    cursor_position=completed_env_ids[-1] if completed_env_ids else None,
                    records_processed=len(completed_env_ids),
                    checkpoint_data={
                        "completed_envelope_ids": completed_env_ids,
                        "recipients_count": recipients_count,
                        "documents_count": documents_count,
                        "completed": final or (len(completed_env_ids) >= len(envelope_ids)),
                    },
                )

            for envelope_id in envelope_ids:
                if envelope_id in completed_set:
                    continue
                if await self._is_cancelled(scan_id):
                    if since_last_checkpoint > 0:
                        await _flush_details_checkpoint(final=False)
                    await self._job_service.cancel_job(scan_id)
                    return

                recipients_payload = await self._api_client.get_envelope_recipients(
                    envelope_id=envelope_id,
                    api_base_url=api_base_url,
                    access_token=access_token,
                    credentials=creds,
                    organization_id=job.organization_id,
                    scan_id=scan_id,
                )
                documents_payload = await self._api_client.get_envelope_documents(
                    envelope_id=envelope_id,
                    api_base_url=api_base_url,
                    access_token=access_token,
                    credentials=creds,
                    organization_id=job.organization_id,
                    scan_id=scan_id,
                )

                detail_path = self._raw_details_dir(scan_id) / f"{envelope_id}.json"
                await asyncio.to_thread(
                    _write_json_atomic_sync,
                    detail_path,
                    {
                        "envelopeId": envelope_id,
                        "recipients": recipients_payload,
                        "documents": documents_payload,
                    },
                )

                recipients_count += sum(
                    len(v) for v in recipients_payload.values() if isinstance(v, list)
                )
                documents_count += len(documents_payload.get("envelopeDocuments", []))

                completed_set.add(envelope_id)
                completed_env_ids.append(envelope_id)
                since_last_checkpoint += 1

                if since_last_checkpoint >= batch_size:
                    await _flush_details_checkpoint(final=False)
                    since_last_checkpoint = 0
                await self._job_service.update_heartbeat(scan_id)

            if since_last_checkpoint > 0 or (envelope_ids and not details_cp_data.get("completed")):
                await _flush_details_checkpoint(final=True)

            # 4. Templates
            total_templates = 0
            if include_templates:
                tpl_cp = (
                    await self._job_service.get_stage_checkpoint(
                        scan_id, CheckpointStage.TEMPLATES.value
                    )
                    if resume
                    else None
                )
                tpl_cp_data = (tpl_cp.checkpoint_data or {}) if tpl_cp else {}
                tpl_done = bool(tpl_cp_data.get("completed", False))
                tpl_page_idx = int(tpl_cp_data.get("page_index", 0))
                tpl_next_uri: str | None = tpl_cp_data.get("next_uri")
                tpl_start_pos = (
                    int(tpl_cp.cursor_position) if (tpl_cp and tpl_cp.cursor_position) else 0
                )
                total_templates = int(tpl_cp.records_processed) if tpl_cp else 0

                while not tpl_done:
                    if await self._is_cancelled(scan_id):
                        await self._job_service.cancel_job(scan_id)
                        return

                    tpl_page = await self._api_client.list_templates(
                        start_position=tpl_start_pos,
                        next_uri=tpl_next_uri,
                        api_base_url=api_base_url,
                        access_token=access_token,
                        credentials=creds,
                        organization_id=job.organization_id,
                        scan_id=scan_id,
                    )
                    tpl_page_idx += 1
                    tpl_path = self._raw_templates_dir(scan_id) / f"page_{tpl_page_idx:04d}.json"
                    await asyncio.to_thread(_write_json_atomic_sync, tpl_path, tpl_page.templates)

                    total_templates += len(tpl_page.templates)
                    tpl_next_uri = tpl_page.next_uri
                    tpl_done = tpl_page.next_position is None
                    tpl_start_pos = (
                        tpl_page.next_position if tpl_page.next_position is not None else 0
                    )

                    await self._job_service.save_checkpoint(
                        scan_id=scan_id,
                        stage=CheckpointStage.TEMPLATES.value,
                        cursor_position=None if tpl_done else str(tpl_start_pos),
                        records_processed=total_templates,
                        checkpoint_data={
                            "page_index": tpl_page_idx,
                            "next_uri": tpl_next_uri,
                            "completed": tpl_done,
                        },
                    )
                    await self._job_service.update_heartbeat(scan_id)

            extraction_stats = {
                "envelopes": len(envelope_ids),
                "recipients": recipients_count,
                "documents": documents_count,
                "templates": total_templates,
            }
            await self._job_service.update_entity_counts(scan_id, extraction_stats)

            # 5. Optional automatic normalization + MinIO upload
            if auto_normalize and self._normalization_service is not None:
                if await self._is_cancelled(scan_id):
                    await self._job_service.cancel_job(scan_id)
                    return
                norm_result = await self._normalization_service.normalize_scan(
                    scan_id=scan_id,
                    output_format=output_format,
                    save_to_disk=True,
                    upload_to_minio=upload_to_minio,
                    complete_on_success=False,
                )
                extraction_stats.update(norm_result.get("table_counts", {}))

            if await self._is_cancelled(scan_id):
                await self._job_service.cancel_job(scan_id)
                return

            await self._job_service.complete_job(scan_id, stats=extraction_stats)
            logger.info("Scan %s completed successfully", scan_id)

        except asyncio.CancelledError:
            if not await self._is_cancelled(scan_id):
                await self._job_service.cancel_job(scan_id)
        except Exception as exc:
            if await self._is_cancelled(scan_id):
                return
            logger.exception("Scan %s failed: %s", scan_id, exc)
            await self._job_service.fail_job(scan_id, str(exc))
        finally:
            hb_stop.set()
            if hb_task is not None:
                try:
                    await hb_task
                except asyncio.CancelledError:
                    pass
