from fastapi import APIRouter

from app.web.routers.apps_router import router as apps_router
from app.web.routers.auth_router import router as auth_router
from app.web.routers.dashboard_router import router as dashboard_router
from app.web.routers.data_router import router as data_router
from app.web.routers.health_router import router as health_router
from app.web.routers.system_router import router as system_router

router = APIRouter()
router.include_router(health_router, prefix="/health", tags=["system"])
router.include_router(system_router, tags=["system"])
router.include_router(auth_router, tags=["auth"])
router.include_router(dashboard_router, prefix="/dashboard", tags=["dashboard"])
router.include_router(apps_router, prefix="/apps", tags=["apps"])
router.include_router(data_router, prefix="/data", tags=["data"])
