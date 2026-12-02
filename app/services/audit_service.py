"""Fire-and-forget audit logging and audit query service."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session_factory
from app.models.audit import AuditLog
from app.utils.pagination import build_pagination_info
from app.utils.serialization import deep_serialize

logger = logging.getLogger(__name__)


class AuditService:
    """Non-blocking audit trail writer and query service."""

    def __init__(self) -> None:
        self._pending_tasks: set[asyncio.Task[None]] = set()

    async def _persist_audit(self, fields: dict[str, Any]) -> None:
        try:
            factory = get_session_factory()
            async with factory() as session:
                record = AuditLog(**fields)
                session.add(record)
                await session.commit()
        except Exception as exc:
            logger.error("Failed to persist audit log entry: %s", exc)

    def write_audit(
        self,
        event_category: str,
        event_type: str,
        organization_id: str | None = None,
        outcome: str = "SUCCESS",
        extra_metadata: dict[str, Any] | None = None,
        actor_client_id: str | None = None,
        actor_role: str | None = None,
        entity_type: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        http_method: str | None = None,
        endpoint: str | None = None,
        request_ip: str | None = None,
        status_code: int | None = None,
        severity: str = "INFO",
        error_detail: str | None = None,
    ) -> asyncio.Task[None] | None:
        """Schedule a non-blocking, fire-and-forget insert into audit_logs."""
        fields: dict[str, Any] = {
            "event_category": event_category,
            "event_type": event_type,
            "actor_client_id": actor_client_id,
            "actor_role": actor_role,
            "organization_id": organization_id,
            "entity_type": entity_type,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "http_method": http_method,
            "endpoint": endpoint,
            "request_ip": request_ip,
            "status_code": status_code,
            "outcome": outcome,
            "severity": severity,
            "error_detail": error_detail,
            "extra_metadata": deep_serialize(extra_metadata) if extra_metadata is not None else None,
        }
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._persist_audit(fields))
            self._pending_tasks.add(task)
            task.add_done_callback(self._pending_tasks.discard)
            return task
        except RuntimeError:
            logger.warning("No running event loop for fire-and-forget audit log")
            return None

    async def flush(self) -> None:
        """Await any pending fire-and-forget audit writes (for graceful shutdown/tests)."""
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)

    async def get_audit_logs(
        self,
        org_id: str | None = None,
        event_category: str | None = None,
        event_type: str | None = None,
        outcome: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 1,
        page_size: int = 20,
        session: AsyncSession | None = None,
    ) -> tuple[list[AuditLog], dict[str, Any]]:
        """Query audit logs with optional filters and pagination."""
        safe_page = max(1, page)
        safe_size = max(1, min(page_size, 100))

        filters = []
        if org_id:
            filters.append(AuditLog.organization_id == org_id)
        if event_category:
            filters.append(AuditLog.event_category == event_category)
        if event_type:
            filters.append(AuditLog.event_type == event_type)
        if outcome:
            filters.append(AuditLog.outcome == outcome)
        if from_date:
            filters.append(AuditLog.created_at >= from_date)
        if to_date:
            filters.append(AuditLog.created_at <= to_date)

        async def _apply(s: AsyncSession) -> tuple[list[AuditLog], dict[str, Any]]:
            count_stmt = select(func.count(AuditLog.id)).where(*filters)
            list_stmt = (
                select(AuditLog)
                .where(*filters)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                .offset((safe_page - 1) * safe_size)
                .limit(safe_size)
            )
            total = int((await s.execute(count_stmt)).scalar_one() or 0)
            items = list((await s.execute(list_stmt)).scalars().all())
            return items, build_pagination_info(safe_page, safe_size, total)

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)

    async def get_audit_stats(
        self,
        window_minutes: int = 60,
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
        """Compute rolling-window audit counts by outcome, category, and event_type."""
        safe_window = max(1, window_minutes)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=safe_window)

        async def _apply(s: AsyncSession) -> dict[str, Any]:
            outcome_rows = (
                await s.execute(
                    select(AuditLog.outcome, func.count(AuditLog.id))
                    .where(AuditLog.created_at >= cutoff)
                    .group_by(AuditLog.outcome)
                )
            ).all()
            category_rows = (
                await s.execute(
                    select(AuditLog.event_category, func.count(AuditLog.id))
                    .where(AuditLog.created_at >= cutoff)
                    .group_by(AuditLog.event_category)
                )
            ).all()
            type_rows = (
                await s.execute(
                    select(AuditLog.event_type, func.count(AuditLog.id))
                    .where(AuditLog.created_at >= cutoff)
                    .group_by(AuditLog.event_type)
                )
            ).all()

            by_outcome = {str(k): int(v) for k, v in outcome_rows}
            by_category = {str(k): int(v) for k, v in category_rows}
            by_event_type = {str(k): int(v) for k, v in type_rows}
            total = sum(by_outcome.values())
            return {
                "window_minutes": safe_window,
                "total": total,
                "by_outcome": by_outcome,
                "by_category": by_category,
                "by_event_type": by_event_type,
            }

        if session is not None:
            return await _apply(session)
        factory = get_session_factory()
        async with factory() as own_session:
            return await _apply(own_session)
