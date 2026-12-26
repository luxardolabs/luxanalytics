"""What website analytics answers with (docs/web-analytics.md, "Reading the numbers")."""

from pydantic import BaseModel


class VisitSummary(BaseModel):
    """`unkept_views` are the page views of browsers that keep no id: views, but no visit."""

    views: int
    unkept_views: int
    visitors: int
    returning: int
    visits: int
    bounces: int
    views_per_visit: float
    median_seconds: float | None

    @property
    def bounce_rate(self) -> float | None:
        return round(self.bounces / self.visits * 100, 1) if self.visits else None


class PageDwell(BaseModel):
    """One page's page views (`visits`), and the time those that reported any were looked at."""

    screen: str
    visits: int
    avg_seconds: float
    median_seconds: float
    max_seconds: int


class WebsiteJourney(BaseModel):
    summary: VisitSummary
    popular_pages: list[tuple[str, int]]
    transitions: list[tuple[str, str, int]]
    entry_points: list[tuple[str, int]]
    exit_pages: list[tuple[str, int]]
    dwell_times: list[PageDwell]
