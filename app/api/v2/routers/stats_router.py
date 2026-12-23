"""Stats API (JSON). A JSON router calls the core service; it is never a view's client.

Cross-app data, so it takes the dashboard session.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_auth
from app.db.database import get_db
from app.schemas.envelope_schema import DataResponse
from app.schemas.stats_schema import StatsOverviewResponse
from app.services.core.analytics_core_service import AnalyticsCoreService

router = APIRouter(dependencies=[Depends(require_auth)])


@router.get(
    "/overview",
    response_model=DataResponse[StatsOverviewResponse],
    name="api.v2.stats.overview",
)
async def get_overview_stats(
    db: AsyncSession = Depends(get_db, scope="function"),
) -> DataResponse[StatsOverviewResponse]:
    overview = await AnalyticsCoreService(db).get_stats_overview(hours=24)
    return DataResponse(data=StatsOverviewResponse.model_validate(overview))
