from fastapi import APIRouter

from app.api.v1.routers.events_router import router as events_router
from app.api.v1.routers.stats_router import router as stats_router

# Mounted at /api/v1 by app.main
router = APIRouter()
router.include_router(events_router, prefix="/events", tags=["events"])
router.include_router(stats_router, prefix="/stats", tags=["stats"])
