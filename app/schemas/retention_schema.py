"""What retention and erasure answer with (docs/adrs/001)."""

from datetime import date, datetime

from pydantic import BaseModel


class AppRetention(BaseModel):
    """One app's line in the retention report. `days` is the retention in force, None for ever."""

    app_id: str
    name: str | None
    deleted: bool
    own_setting: bool
    days: int | None
    events: int
    oldest: datetime | None
    past_retention: int
    days_stored: int


class DueDay(BaseModel):
    """A whole UTC day of one app's events that is past the app's retention."""

    app_id: str
    day: date
    events: int


class PersonFound(BaseModel):
    """What is held under one id."""

    events_by_app: dict[str, int]
    device_apps: list[str]
    linked_ids: list[str]
    more_linked: bool


class PersonErased(BaseModel):
    events: int
    devices: int
