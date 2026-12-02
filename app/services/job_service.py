"""Job tracking, checkpointing, crash detection, and cleanup service."""

from __future__ import annotations

import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, get_settings
from app.db import get_session_factory
from app.models.job import (
    ACTIVE_JOB_STATUSES,
    IN_PROGRESS_JOB_STATUSES,
    Job,
    JobCheckpoint,
    JobStatus,
    validate_job_transition,
)
from app.schemas.credentials import DocuSignCredentials
from app.utils.encryption import Encrypter
from app.utils.pagination import build_pagination_info
from app.utils.serialization import deep_serialize

logger = logging.getLogger(__name__)

_SECRET_CONFIG_KEYS = frozenset(
    {
        "credentials",
        "private_key",
        "private_key_path",
        "access_token",
        "refresh_token",
        "secret",
        "secret_key",
        "password",
        "authorization",
    }
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _sanitize_request_config(config: Any) -> Any:
    """Recursively strip credential and secret fields before persisting request_config."""
    if config is None:
        return {}
    if isinstance(config, dict):
        sanitized: dict[str, Any] = {}
        for k, v in config.items():
            key_str = str(k)
            lowered = key_str.lower()
            if lowered in _SECRET_CONFIG_KEYS or any(
                s in lowered for s in ("private_key", "secret", "password", "access_token")
            ):
                continue
            sanitized[key_str] = _sanitize_request_config(v)
        return sanitized
    if isinstance(config, (list, tuple)):
        return [_sanitize_request_config(item) for item in config]
    return deep_serialize(config)


class JobService:
    """Manages Job and JobCheckpoint persistence and lifecycle transitions."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._encrypter = (
            Encrypter(self._settings.ENCRYPTION_KEY)
            if self._settings.ENCRYPTION_KEY
            else Encrypter()
        )

    def _scan_dir(self, scan_id: str) -> Path:
        return Path(self._settings.DATA_DIR) / scan_id

    def encrypt_credentials(self, credentials: DocuSignCredentials | None) -> str | None:
        """Encrypt credentials JSON with Fernet if credentials are supplied."""
        if credentials is None:
            return None
        payload = credentials.model_dump_json(exclude_none=True)
        if payload == "{}":
            return None
        return self._encrypter.encrypt(payload)

    def decrypt_credentials(self, encrypted_blob: str | None) -> DocuSignCredentials | None:
        """Decrypt Fernet-encrypted credentials blob, returning None if absent."""
        if not encrypted_blob:
            return None
        raw = self._encrypter.decrypt(encrypted_blob)
        return DocuSignCredentials.model_validate_json(raw)

    async def create_job(
        self,
        scan_id: str,
        organization_id: str,
        date_range_from: datetime,
        date_range_to: datetime | None = None,
        request_config: dict[str, Any] | None = None,
        credentials: DocuSignCredentials | None = None,
        session: AsyncSession | None = None,
    ) -> Job:
        """Create a new Job record in PENDING status without ever storing plain credentials."""
        now = _utcnow()
        job = Job(
            id=scan_id,
            organization_id=organization_id,
            status=JobStatus.PENDING.value,
            date_range_from=date_range_from,
            date_range_to=date_range_to,
            request_config=_sanitize_request_config(request_config),
            encrypted_credentials=self.encrypt_credentials(credentials),
            entity_record_counts={},
            last_heartbeat=now,
        )
        if session is not None:
            session.add(job)
            await session.commit()
            loaded = await self._load_job(session, scan_id)
            assert loaded is not None
            return loaded

        factory = get_session_factory()
        async with factory() as own_session:
            own_session.add(job)
            await own_session.commit()
            loaded = await self._load_job(own_session, scan_id)
            assert loaded is not None
            return loaded

    async def _load_job(self, session: AsyncSession, scan_id: str) -> Job | None:
        stmt = (
            select(Job)
            .options(selectinload(Job.checkpoints))
            .where(Job.id == scan_id)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def get_job(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> Job | None:
        """Fetch a Job by scan_id, including its checkpoints."""
        if session is not None:
            return await self._load_job(session, scan_id)

        factory = get_session_factory()
        async with factory() as own_session:
            return await self._load_job(own_session, scan_id)

    async def update_job_status(
        self,
        scan_id: str,
        status: JobStatus | str,
        error_message: str | None = None,
        session: AsyncSession | None = None,
    ) -> Job | None:
        """Transition a Job's status (enforcing the state machine) and update timestamps."""
        status_val = status.value if isinstance(status, JobStatus) else status

        async def _apply(s: AsyncSession) -> Job | None:
            job = await self._load_job(s, scan_id)
            if job is None:
                return None
            if job.status != status_val:
                validate_job_transition(job.status, status_val)
            now = _utcnow()
            job.status = status_val
            job.last_heartbeat = now
            if status_val == JobStatus.FETCHING_ENVELOPES.value and job.started_at is None:
                job.started_at = now
            if error_message is not None:
                job.error_message = error_message
            elif status_val in ACTIVE_JOB_STATUSES:
                job.error_message = None
            await s.commit()
            return await self._load_job(s, scan_id)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def mark_started(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> None:
        """Record started_at when background execution begins (idempotent)."""
        async def _apply(s: AsyncSession) -> None:
            job = await s.get(Job, scan_id)
            if job is not None:
                now = _utcnow()
                if job.started_at is None:
                    job.started_at = now
                job.last_heartbeat = now
                await s.commit()

        if session is not None:
            await _apply(session)
            return
        factory = get_session_factory()
        async with factory() as own_session:
            await _apply(own_session)

    async def update_heartbeat(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> None:
        """Update last_heartbeat timestamp only while the job is in an active state."""
        async def _apply(s: AsyncSession) -> None:
            job = await s.get(Job, scan_id)
            if job is not None and job.status in ACTIVE_JOB_STATUSES:
                job.last_heartbeat = _utcnow()
                await s.commit()

        if session is not None:
            await _apply(session)
            return
        factory = get_session_factory()
        async with factory() as own_session:
            await _apply(own_session)

    async def save_checkpoint(
        self,
        scan_id: str,
        stage: str,
        cursor_position: str | None = None,
        records_processed: int = 0,
        checkpoint_data: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> JobCheckpoint:
        """Upsert checkpoint state for (scan_id, stage) and refresh heartbeat."""
        async def _apply(s: AsyncSession) -> JobCheckpoint:
            stmt = select(JobCheckpoint).where(
                JobCheckpoint.job_id == scan_id,
                JobCheckpoint.stage == stage,
            )
            cp = (await s.execute(stmt)).scalar_one_or_none()
            now = _utcnow()
            if cp is None:
                cp = JobCheckpoint(
                    job_id=scan_id,
                    stage=stage,
                    cursor_position=cursor_position,
                    records_processed=records_processed,
                    checkpoint_data=checkpoint_data,
                    last_updated_at=now,
                )
                s.add(cp)
            else:
                cp.cursor_position = cursor_position
                cp.records_processed = records_processed
                cp.checkpoint_data = checkpoint_data
                cp.last_updated_at = now

            job = await s.get(Job, scan_id)
            if job is not None:
                job.last_heartbeat = now

            await s.commit()
            await s.refresh(cp)
            return cp

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def get_latest_checkpoint(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> JobCheckpoint | None:
        """Return the most recently updated checkpoint for a job."""
        stmt = (
            select(JobCheckpoint)
            .where(JobCheckpoint.job_id == scan_id)
            .order_by(JobCheckpoint.last_updated_at.desc(), JobCheckpoint.id.desc())
            .limit(1)
        )
        if session is not None:
            return (await session.execute(stmt)).scalar_one_or_none()
        factory = get_session_factory()
        async with factory() as own_session:
            return (await own_session.execute(stmt)).scalar_one_or_none()

    async def get_stage_checkpoint(
        self, scan_id: str, stage: str, session: AsyncSession | None = None
    ) -> JobCheckpoint | None:
        """Return the checkpoint for a specific stage of a job."""
        stmt = select(JobCheckpoint).where(
            JobCheckpoint.job_id == scan_id,
            JobCheckpoint.stage == stage,
        )
        if session is not None:
            return (await session.execute(stmt)).scalar_one_or_none()
        factory = get_session_factory()
        async with factory() as own_session:
            return (await own_session.execute(stmt)).scalar_one_or_none()

    async def update_entity_counts(
        self,
        scan_id: str,
        counts: dict[str, Any],
        normalized_at: datetime | None = None,
        minio_uploaded_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> Job | None:
        """Update job entity counts and optional normalization/upload timestamps."""
        async def _apply(s: AsyncSession) -> Job | None:
            job = await s.get(Job, scan_id)
            if job is None:
                return None
            merged = dict(job.entity_record_counts or {})
            merged.update(counts)
            job.entity_record_counts = merged
            if normalized_at is not None:
                job.normalized_at = normalized_at
            if minio_uploaded_at is not None:
                job.minio_uploaded_at = minio_uploaded_at
            job.last_heartbeat = _utcnow()
            await s.commit()
            await s.refresh(job)
            return job

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def complete_job(
        self,
        scan_id: str,
        stats: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> Job | None:
        """Mark a job COMPLETED and store final statistics."""
        async def _apply(s: AsyncSession) -> Job | None:
            job = await self._load_job(s, scan_id)
            if job is None:
                return None
            validate_job_transition(job.status, JobStatus.COMPLETED.value)
            now = _utcnow()
            job.status = JobStatus.COMPLETED.value
            job.completed_at = now
            job.last_heartbeat = now
            job.error_message = None
            if stats is not None:
                merged = dict(job.entity_record_counts or {})
                merged.update(stats)
                job.entity_record_counts = merged
            await s.commit()
            return await self._load_job(s, scan_id)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def fail_job(
        self,
        scan_id: str,
        error: str | BaseException,
        session: AsyncSession | None = None,
    ) -> Job | None:
        """Mark a job FAILED with an error message."""
        async def _apply(s: AsyncSession) -> Job | None:
            job = await self._load_job(s, scan_id)
            if job is None:
                return None
            if job.status == JobStatus.FAILED.value:
                return job
            validate_job_transition(job.status, JobStatus.FAILED.value)
            now = _utcnow()
            job.status = JobStatus.FAILED.value
            job.error_message = str(error)[:4000]
            job.completed_at = now
            job.last_heartbeat = now
            await s.commit()
            return await self._load_job(s, scan_id)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def cancel_job(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> Job | None:
        """Mark a job CANCELLED."""
        async def _apply(s: AsyncSession) -> Job | None:
            job = await self._load_job(s, scan_id)
            if job is None:
                return None
            if job.status != JobStatus.CANCELLED.value:
                validate_job_transition(job.status, JobStatus.CANCELLED.value)
            now = _utcnow()
            job.status = JobStatus.CANCELLED.value
            job.completed_at = now
            job.last_heartbeat = now
            await s.commit()
            return await self._load_job(s, scan_id)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def detect_crashed_jobs(
        self,
        timeout_minutes: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[str]:
        """Flag jobs in an in-progress state with stale heartbeats as CRASHED."""
        timeout = (
            timeout_minutes
            if timeout_minutes is not None
            else self._settings.CRASH_TIMEOUT_MINUTES
        )
        cutoff = _utcnow() - timedelta(minutes=timeout)

        async def _apply(s: AsyncSession) -> list[str]:
            stmt = select(Job).where(
                Job.status.in_(IN_PROGRESS_JOB_STATUSES),
                Job.last_heartbeat < cutoff,
            )
            stale_jobs = (await s.execute(stmt)).scalars().all()
            crashed_ids: list[str] = []
            for job in stale_jobs:
                job.status = JobStatus.CRASHED.value
                job.error_message = (
                    f"Heartbeat stale for more than {timeout} minute(s); marked CRASHED."
                )
                job.completed_at = _utcnow()
                crashed_ids.append(job.id)
            if crashed_ids:
                await s.commit()
                logger.warning("Marked %d stale job(s) as CRASHED: %s", len(crashed_ids), crashed_ids)
            return crashed_ids

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def mark_abandoned_jobs_on_startup(
        self, session: AsyncSession | None = None
    ) -> list[str]:
        """Mark jobs still in an in-progress state at process startup as CRASHED."""
        async def _apply(s: AsyncSession) -> list[str]:
            stmt = select(Job).where(Job.status.in_(IN_PROGRESS_JOB_STATUSES))
            jobs = (await s.execute(stmt)).scalars().all()
            ids: list[str] = []
            for job in jobs:
                job.status = JobStatus.CRASHED.value
                job.error_message = "Service restarted while job was in progress."
                job.completed_at = _utcnow()
                ids.append(job.id)
            if ids:
                await s.commit()
                logger.warning("Marked %d abandoned in-progress job(s) CRASHED on startup", len(ids))
            return ids

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def list_jobs(
        self,
        organization_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        session: AsyncSession | None = None,
    ) -> tuple[list[Job], dict[str, Any]]:
        """Return paginated jobs optionally filtered by organization_id."""
        safe_page = max(1, page)
        safe_size = max(1, min(page_size, 100))

        async def _apply(s: AsyncSession) -> tuple[list[Job], dict[str, Any]]:
            count_stmt = select(func.count(Job.id))
            list_stmt = (
                select(Job)
                .options(selectinload(Job.checkpoints))
                .order_by(Job.created_at.desc())
                .offset((safe_page - 1) * safe_size)
                .limit(safe_size)
            )
            if organization_id:
                count_stmt = count_stmt.where(Job.organization_id == organization_id)
                list_stmt = list_stmt.where(Job.organization_id == organization_id)

            total = int((await s.execute(count_stmt)).scalar_one() or 0)
            items = list((await s.execute(list_stmt)).scalars().all())
            return items, build_pagination_info(safe_page, safe_size, total)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def get_statistics(
        self, session: AsyncSession | None = None
    ) -> dict[str, Any]:
        """Return aggregate job counts grouped by status."""
        stmt = select(Job.status, func.count(Job.id)).group_by(Job.status)

        async def _apply(s: AsyncSession) -> dict[str, Any]:
            rows = (await s.execute(stmt)).all()
            by_status = {str(status): int(cnt) for status, cnt in rows}
            total = sum(by_status.values())
            return {"total": total, "by_status": by_status}

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def delete_job(
        self, scan_id: str, session: AsyncSession | None = None
    ) -> tuple[bool, str | None]:
        """Delete a non-active job row and its local scan files."""
        async def _apply(s: AsyncSession) -> tuple[bool, str | None]:
            job = await s.get(Job, scan_id)
            if job is None:
                return False, "not_found"
            if job.status in ACTIVE_JOB_STATUSES:
                return False, "active"
            await s.delete(job)
            await s.commit()
            scan_dir = self._scan_dir(scan_id)
            if scan_dir.exists():
                shutil.rmtree(scan_dir, ignore_errors=True)
            return True, None

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def cleanup_old_jobs(
        self, days_old: int = 30, session: AsyncSession | None = None
    ) -> int:
        """Delete completed/terminal jobs and local files older than days_old."""
        cutoff = _utcnow() - timedelta(days=max(0, days_old))

        async def _apply(s: AsyncSession) -> int:
            stmt = select(Job.id).where(
                Job.status.notin_(ACTIVE_JOB_STATUSES),
                Job.created_at < cutoff,
            )
            old_ids = list((await s.execute(stmt)).scalars().all())
            if not old_ids:
                return 0
            await s.execute(delete(Job).where(Job.id.in_(old_ids)))
            await s.commit()
            for scan_id in old_ids:
                scan_dir = self._scan_dir(scan_id)
                if scan_dir.exists():
                    shutil.rmtree(scan_dir, ignore_errors=True)
            return len(old_ids)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)
