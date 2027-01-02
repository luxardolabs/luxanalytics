"""What website analytics answers with (docs/web-analytics.md, "Reading the numbers")."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime

from pydantic import BaseModel

# The referrer of a visit that names none.
NO_REFERRER = "Direct or unknown"


@dataclass(frozen=True)
class WebSelection:
    """The visits a page is about: a website's, that began from `start` (None: ever) until `end`, and
    match every one of `filters` ({dimension: value}, the dimensions of web_crud)."""

    app_id: str
    start: datetime | None
    end: datetime
    filters: Mapping[str, str] = field(default_factory=dict)

    def before(self) -> WebSelection | None:
        """The same, over the period of the same length just before."""
        if self.start is None or self.end <= self.start:
            return None
        return replace(self, start=self.start - (self.end - self.start), end=self.start)


def percentage(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


class VisitSummary(BaseModel):
    """`unkept_views` are the page views of browsers that keep no id: views, but no visit."""

    views: int
    unkept_views: int
    visitors: int
    returning: int
    visits: int
    bounces: int
    acted: int
    views_per_visit: float
    median_seconds: float | None

    @property
    def new(self) -> int:
        # Counted a moment apart: a visitor who returned in between is in the second only.
        return max(self.visitors - self.returning, 0)

    @property
    def bounce_rate(self) -> float | None:
        return percentage(self.bounces, self.visits)

    @property
    def action_rate(self) -> float | None:
        return percentage(self.acted, self.visits)


class ValueVisits(BaseModel):
    """The visits that share one value of a dimension: how many saw a single page, and how many did
    something there (a link, a download, a form, a named action)."""

    value: str
    visits: int
    bounces: int
    acted: int

    @property
    def bounce_rate(self) -> float | None:
        return percentage(self.bounces, self.visits)

    @property
    def action_rate(self) -> float | None:
        return percentage(self.acted, self.visits)


class WebsiteTotals(BaseModel):
    """One line of the list of all websites."""

    app_id: str
    visitors: int = 0
    visits: int = 0
    bounces: int = 0
    acted: int = 0

    @property
    def bounce_rate(self) -> float | None:
        return percentage(self.bounces, self.visits)

    @property
    def action_rate(self) -> float | None:
        return percentage(self.acted, self.visits)


class TimelinePoint(BaseModel):
    """The page views from `start` until `end`."""

    start: datetime
    end: datetime
    views: int


class ScreensShown(BaseModel):
    """What the website's screens with nobody at them showed (docs/adrs/008)."""

    screens: int
    hours: float
    # (the day, or the week or month of a long range; the screens on in it), one with none too.
    days: list[tuple[datetime, int]]
    # (page, screens, hours), the longest shown first.
    pages: list[tuple[str, int, float]]


class WebsiteVisit(BaseModel):
    """One visit: how it arrived, where it began and ended, how much it did."""

    session_id: str
    received_at: datetime
    page_views: int
    actions: int
    seconds: int | None
    entry: str | None
    exit: str | None
    # The referrer and the campaign's tags; the city and the country; the device, browser and system.
    came_by: list[str]
    place: list[str]
    used: list[str]


class VisitStep(BaseModel):
    """A page a visit opened, or something done there, in the order of the browser's clock."""

    at: datetime
    # The page's path, or what was done.
    text: str
    is_page: bool
    seconds: float | None = None
    missing: bool = False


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
