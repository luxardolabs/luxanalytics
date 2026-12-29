from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.retention_days import check_days
from app.core.visible_text import blank, hides_characters
from app.models.enum_model import AppKind
from app.schemas.web_event_schema import HOST


def _no_nul(value: str | None) -> str | None:
    """Text the database stores cannot hold a NUL byte."""
    if value is not None and "\x00" in value:
        raise ValueError("must not contain a NUL byte")
    return value


def _has_visible_character(value: str) -> str:
    """A name of only zero-width, format or filler characters lists as an empty row, and one that
    holds any renders unlike what is stored (a lookalike of another app's name)."""
    if blank(value):
        raise ValueError("must have a visible character")
    if hides_characters(value):
        raise ValueError("must not contain zero-width or text-direction characters")
    return value


def _blank_is_none(value: object) -> object:
    """A written optional text field holding nothing visible is cleared, not stored."""
    return None if isinstance(value, str) and blank(value) else value


# A name written by a form: surrounding whitespace is dropped and something visible must remain.
# Only the write models use it; AppRow reads a stored name as it is, so an app stored with a blank
# name still lists and opens.
AppName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
    AfterValidator(_has_visible_character),
]


MAX_HOSTS = 20


def _host_list(value: object) -> object:
    """Host names as a person types them: separated by commas or spaces, any case, each once."""
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    if isinstance(value, list):
        return list(
            dict.fromkeys(h.lower() if isinstance(h, str) else h for h in value)
        )
    return value


def _host_names(hosts: list[str]) -> list[str]:
    if not all(HOST.fullmatch(host) for host in hosts):
        raise ValueError(
            "must be host names such as www.example.com, with no https:// or path"
        )
    return hosts


HostNames = Annotated[
    list[str],
    BeforeValidator(_host_list),
    AfterValidator(_host_names),
    Field(max_length=MAX_HOSTS),
]


def _keep_days(value: int | None) -> int | None:
    return value if not value else check_days(value)


# An app's own retention as the form sends it: blank = the server's, 0 = keep everything, or days.
RetentionDays = Annotated[
    int | None, BeforeValidator(_blank_is_none), AfterValidator(_keep_days)
]


class AppBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    organization: str | None = Field(None, max_length=255)
    description: str | None = None
    app_metadata: dict[str, Any] = Field(default_factory=dict)

    _text_has_no_nul = field_validator("name", "organization", "description")(_no_nul)


class AppCreate(AppBase):
    name: AppName
    # Lowercase letters, digits, underscores and hyphens, starting with a letter or digit: an
    # app_id is a URL path segment, a cookie value and a query value, so it carries none of the
    # characters those need escaped. Checked at creation only; stored app_ids are read as they are.
    app_id: str = Field(
        ..., min_length=1, max_length=255, pattern=r"^[a-z0-9][a-z0-9_-]*$"
    )
    kind: AppKind = AppKind.MOBILE
    allowed_hosts: HostNames = Field(default_factory=list)
    retention_days: RetentionDays = None

    @model_validator(mode="after")
    def _a_website_has_hosts(self) -> Self:
        if self.kind == AppKind.WEB and not self.allowed_hosts:
            raise ValueError("a website needs at least one host name")
        if self.kind != AppKind.WEB and self.allowed_hosts:
            raise ValueError("only an app of type Website has host names")
        return self

    _blank_text_is_none = field_validator("organization", "description", mode="before")(
        _blank_is_none
    )


class AppUpdate(BaseModel):
    name: AppName | None = None
    organization: str | None = Field(None, max_length=255)
    description: str | None = None
    is_active: bool | None = None
    app_metadata: dict[str, Any] | None = None
    allowed_hosts: HostNames | None = Field(None, min_length=1)
    retention_days: RetentionDays = None

    _text_has_no_nul = field_validator("name", "organization", "description")(_no_nul)
    _blank_text_is_none = field_validator("organization", "description", mode="before")(
        _blank_is_none
    )


class AppEditForm(BaseModel):
    """The edit form as the browser posts it: every field optional and unconstrained, because the
    limits live on AppUpdate, which answers a refused field in the form's own error box. A text
    field the browser sent empty is "" (the person cleared it); one it did not send is None
    (leave it). The Active checkbox is omitted when unchecked, so is_active is None when absent:
    the view reads that as False only on the browser's form, which always sends the name."""

    name: str | None = None
    organization: str | None = None
    description: str | None = None
    allowed_hosts: str | None = None
    retention_days: str | None = None
    is_active: bool | None = None


class AppRow(AppBase):
    """An app's stored columns, read from the ORM row (no derived fields). A stored row is always
    readable: the name carries no length rule here (the write models hold them), so one row with
    an empty name cannot fail the list, the export or a panel."""

    name: str
    id: UUID
    public_id: str
    project_id: str
    app_id: str
    kind: AppKind
    allowed_hosts: list[str]
    retention_days: int | None
    is_active: bool
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class AppUrls(BaseModel):
    """Finished hrefs for one app's actions, resolved by route name in the view."""

    detail: str
    edit: str
    update: str
    new_dsn: str
    dashboard: str


class AppResponse(AppRow):
    """An app as the dashboard shows it: its columns, the DSN the SDK is configured with, and for a
    website the path its proxy sends events to."""

    dsn: str
    is_website: bool
    hosts_text: str
    retention_value: str
    retention_text: str
    beacon_endpoint: str
    urls: AppUrls


class AppListItem(BaseModel):
    """One row of the apps list."""

    app_id: str
    name: str
    organization: str | None
    is_active: bool
    public_id: str
    dsn: str
    event_count: int
    urls: AppUrls


class AppStats(BaseModel):
    total_events: int
    unique_users: int
    unique_sessions: int
