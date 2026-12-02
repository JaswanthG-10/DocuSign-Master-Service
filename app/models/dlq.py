"""ORM model for dead-letter queue entries of exhausted external calls."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class FailedExternalCall(Base):
    """Records an external call (DocuSign or MinIO) that exhausted all retries."""

    __tablename__ = "failed_external_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_service: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    operation: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    organization_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    scan_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_error: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="FAILED", index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
