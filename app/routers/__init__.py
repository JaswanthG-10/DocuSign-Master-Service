"""FastAPI routers package."""

from app.routers.audit import router as audit_router
from app.routers.credentials import router as credentials_router
from app.routers.health import router as health_router
from app.routers.maintenance import router as maintenance_router
from app.routers.normalization import router as normalization_router
from app.routers.scan import router as scan_router

__all__ = [
    "audit_router",
    "credentials_router",
    "health_router",
    "maintenance_router",
    "normalization_router",
    "scan_router",
]
