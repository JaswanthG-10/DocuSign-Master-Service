"""ORM models for extraction jobs and checkpoints."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class JobStatus(str, Enum):
    """Lifecycle states for a DocuSign extraction job."""

    PENDING = "PENDING"
    FETCHING_ENVELOPES = "FETCHING_ENVELOPES"
    FETCHING_DETAILS = "FETCHING_DETAILS"
    NORMALIZING = "NORMALIZING"
    UPLOADING_TO_MINIO = "UPLOADING_TO_MINIO"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    CRASHED = "CRASHED"


ACTIVE_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.PENDING.value,
    JobStatus.FETCHING_ENVELOPES.value,
    JobStatus.FETCHING_DETAILS.value,
    JobStatus.NORMALIZING.value,
    JobStatus.UPLOADING_TO_MINIO.value,
)

IN_PROGRESS_JOB_STATUSES: tuple[str, ...] = (
    JobStatus.FETCHING_ENVELOPES.value,
    JobStatus.FETCHING_DETAILS.value,
    JobStatus.NORMALIZING.value,
    JobStatus.UPLOADING_TO_MINIO.value,
)

VALID_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    JobStatus.PENDING.value: frozenset(
        {
            JobStatus.FETCHING_ENVELOPES.value,
            JobStatus.NORMALIZING.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.CRASHED.value,
        }
    ),
    JobStatus.FETCHING_ENVELOPES.value: frozenset(
        {
            JobStatus.FETCHING_DETAILS.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.CRASHED.value,
        }
    ),
    JobStatus.FETCHING_DETAILS.value: frozenset(
        {
            JobStatus.NORMALIZING.value,
            JobStatus.UPLOADING_TO_MINIO.value,
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.CRASHED.value,
        }
    ),
    JobStatus.NORMALIZING.value: frozenset(
        {
            JobStatus.UPLOADING_TO_MINIO.value,
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.CRASHED.value,
        }
    ),
    JobStatus.UPLOADING_TO_MINIO.value: frozenset(
        {
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.CRASHED.value,
        }
    ),
    JobStatus.COMPLETED.value: frozenset(
        {
            JobStatus.NORMALIZING.value,
        }
    ),
    JobStatus.FAILED.value: frozenset(
        {
            JobStatus.PENDING.value,
        }
    ),
    JobStatus.CANCELLED.value: frozenset(
        {
            JobStatus.PENDING.value,
        }
    ),
    JobStatus.CRASHED.value: frozenset(
        {
            JobStatus.PENDING.value,
        }
    ),
}


class InvalidStateTransitionError(ValueError):
    """Raised when a job status transition violates the lifecycle state machine."""

    def __init__(self, current_status: str, target_status: str) -> None:
        super().__init__(f"Invalid job state transition: {current_status} -> {target_status}")
        self.current_status = current_status
        self.target_status = target_status


def validate_job_transition(current_status: str, target_status: str) -> None:
    """Validate transition against VALID_JOB_TRANSITIONS, raising InvalidStateTransitionError."""
    allowed = VALID_JOB_TRANSITIONS.get(current_status, frozenset())
    if target_status not in allowed:
        raise InvalidStateTransitionError(current_status, target_status)


class CheckpointStage(str, Enum):
    """Valid checkpoint stages during extraction."""

    ENVELOPES = "envelopes"
    DETAILS = "details"
    TEMPLATES = "templates"


class Job(Base):
    """Represents one extraction run for one DocuSign account."""

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=JobStatus.PENDING.value, index=True
    )
    date_range_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    date_range_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_config: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    encrypted_credentials: Mapped[str | None] = mapped_column(Text, nullable=True)
    entity_record_counts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    normalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    minio_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    checkpoints: Mapped[list["JobCheckpoint"]] = relationship(
        "JobCheckpoint",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="JobCheckpoint.id",
    )


class JobCheckpoint(Base):
    """Persisted progress cursor for resuming or recovering an extraction job."""

    __tablename__ = "job_checkpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    cursor_position: Mapped[str | None] = mapped_column(String(256), nullable=True)
    records_processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    checkpoint_data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    last_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    job: Mapped[Job] = relationship("Job", back_populates="checkpoints")
