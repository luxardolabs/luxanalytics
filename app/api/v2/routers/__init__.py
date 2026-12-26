from fastapi import APIRouter

from app.api.v2.routers.events_router import router as events_router
from app.api.v2.routers.stats_router import router as stats_router
from app.api.v2.routers.web_router import router as web_router

# Mounted at /api/v2 by app.main
router = APIRouter()
router.include_router(events_router, prefix="/events", tags=["events"])
router.include_router(stats_router, prefix="/stats", tags=["stats"])
router.include_router(web_router, prefix="/web", tags=["web"])
