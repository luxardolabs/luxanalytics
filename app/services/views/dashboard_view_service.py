"""DashboardViewService — the web seam for the dashboard pages and HTMX partials.

Each method assembles one template's whole context from AnalyticsCoreService (the core business
logic): the filter values the template echoes back, the branch a page takes (the journey needs an
app, search replaces paging), and the 404 for a missing event. Routers render; they compose
nothing. Architecture: Router -> DashboardViewService -> AnalyticsCoreService -> CRUD -> DB
"""

import html
from collections.abc import Iterable
from functools import partial
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import build_pagination, fetch_page
from app.core.query_params import (
    MAX_ENCODED_APP_ID,
    WEB_FILTERS,
    TextFilter,
    WebQuery,
)
from app.core.safe_redirect import safe_redirect_target
from app.core.telemetry import create_service_span
from app.core.visible_text import blank
from app.models.enum_model import AppKind
from app.schemas.event_schema import EventInDB
from app.services.core.analytics_core_service import AnalyticsCoreService
from app.services.views.web_filter_view_service import (
    WebPageAddress,
    web_page_context,
    web_selection,
)
from app.web.template_filters import friendly_name

# The cookie the nav app selector sets (POST /set-app-context).
APP_CONTEXT_COOKIE = "analytics_app_id"
# What a page link says for All Apps: the emitted paginated_url drops an empty ?app_id=.
ALL_APPS_PARAM = "all_apps"

# A text search shows one page of this many matches instead of the paged list.
SEARCH_LIMIT = 50
TOP_SCREENS_CHARTED = 10
SESSION_TYPES_SHOWN = 5
KEY_EXAMPLES_SHOWN = 3

# Rows per page of the events list.
EVENTS_PER_PAGE = 50

Context = dict[str, Any]

# ── Presentation the view decides (fw.no_template_logic) ────────────────
# Chart configs, a variant per insight and a class per performance category are built here, and the
# templates only serialize or print them. Tailwind scans this directory for the class names.

# The info_box variant for each insight type a page's core reports; anything else is "brand".
DEVICE_INSIGHT_VARIANTS = {"info": "brand", "warning": "amber", "attention": "danger"}
PERFORMANCE_INSIGHT_VARIANTS = {
    "positive": "brand",
    "warning": "amber",
    "attention": "danger",
}

# A performance category's threshold card, and its colour in an operation's distribution bar.
CATEGORY_CARD_CLASSES = {
    "excellent": "border-green-500/30 bg-green-500/5 text-green-400",
    "good": "border-green-500/20 bg-green-500/5 text-green-300",
    "average": "border-amber-500/20 bg-amber-500/5 text-amber-400",
    "slow": "border-orange-500/20 bg-orange-500/5 text-orange-400",
    "very_slow": "border-red-500/20 bg-red-500/5 text-red-400",
}
CATEGORY_BAR_CLASSES = {
    "excellent": "bg-green-500",
    "good": "bg-green-400",
    "average": "bg-amber-400",
    "slow": "bg-orange-500",
    "very_slow": "bg-red-500",
}

# What the Journey page calls a mobile app's screens and a website's pages.
MOBILE_WORDS = {
    "flow": "User Flow",
    "transitions": "Screen Transitions",
    "screen": "Screen",
    "dwell": "Time Spent Per Screen",
    "exit": "Top Exit Screen",
    "exits": "Where Users Leave",
    "exits_note": "Last screen viewed before app goes to background",
    "popularity": "Screen Popularity",
    "seen": "Visits",
}
WEBSITE_WORDS = {
    "flow": "Visitor Flow",
    "transitions": "Page Transitions",
    "screen": "Page",
    "dwell": "Time Spent Per Page",
    "exit": "Top Exit Page",
    "exits": "Where Visitors Leave",
    "exits_note": "Last page of each visit",
    "popularity": "Page Popularity",
    "seen": "Views",
}

_CHART_TOOLTIP = {
    "backgroundColor": "#282828",
    "borderColor": "#3f3f3f",
    "borderWidth": 1,
    "titleColor": "#ffa500",
    "bodyColor": "#e2e8f0",
}
HEATMAP_COLORS = ["#1e1b2e", "#4a2800", "#b36200", "#ffa500", "#ffd080"]


def _with_variants(insights: list[Context], variants: dict[str, str]) -> list[Context]:
    return [{**i, "variant": variants.get(i["type"], "brand")} for i in insights]


def timeline_chart_config(
    labels: list[str], counts: list[int], counted: str = "Events"
) -> Context:
    """Chart.js: events per bucket, a filled brand-orange line on a time axis."""
    return {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": counted,
                    "data": counts,
                    "borderColor": "#ffa500",
                    "backgroundColor": "rgba(255, 165, 0, 0.08)",
                    "borderWidth": 2,
                    "fill": True,
                    "tension": 0.3,
                    "pointRadius": 0,
                    "pointHitRadius": 10,
                }
            ],
        },
        "options": {
            "responsive": True,
            "maintainAspectRatio": False,
            "interaction": {"intersect": False, "mode": "index"},
            "plugins": {"legend": {"display": False}, "tooltip": _CHART_TOOLTIP},
            "scales": {
                "x": {
                    "type": "time",
                    "time": {"tooltipFormat": "MMM d, h:mm a"},
                    "ticks": {"color": "#64748b", "maxTicksLimit": 12},
                    "grid": {"color": "#282828"},
                },
                "y": {
                    "beginAtZero": True,
                    "ticks": {"color": "#64748b"},
                    "grid": {"color": "#282828"},
                },
            },
        },
    }


def error_timeline_chart_config(labels: list[str], counts: list[int]) -> Context:
    """Chart.js: errors per hour, red bars."""
    return {
        "type": "bar",
        "data": {
            "labels": labels,
            "datasets": [
                {
                    "label": "Errors",
                    "data": counts,
                    "backgroundColor": "rgba(217, 74, 74, 0.6)",
                    "borderColor": "#d94a4a",
                    "borderWidth": 1,
                }
            ],
        },
        "options": {
            "responsive": True,
            "maintainAspectRatio": False,
            "plugins": {"legend": {"display": False}},
            "scales": {
                "x": {"ticks": {"color": "#64748b"}, "grid": {"color": "#1e293b"}},
                "y": {
                    "beginAtZero": True,
                    "ticks": {"color": "#64748b"},
                    "grid": {"color": "#1e293b"},
                },
            },
        },
    }


def event_types_chart_config(pie_data: list[Context]) -> Context:
    """ECharts: the top event types as a donut."""
    return {
        "backgroundColor": "transparent",
        "tooltip": {"trigger": "item", "formatter": "{b}: {c} ({d}%)"},
        "series": [
            {
                "type": "pie",
                "radius": ["40%", "70%"],
                "center": ["50%", "50%"],
                "avoidLabelOverlap": True,
                "itemStyle": {
                    "borderRadius": 6,
                    "borderColor": "#121212",
                    "borderWidth": 2,
                },
                "label": {"color": "#94a3b8", "fontSize": 11},
                "emphasis": {
                    "label": {
                        "show": True,
                        "fontSize": 14,
                        "fontWeight": "bold",
                        "color": "#ffffff",
                    }
                },
                "data": pie_data,
            }
        ],
    }


def top_screens_chart_config(labels: list[str], totals: list[int]) -> Context:
    """ECharts: the busiest screens as horizontal brand-orange bars."""
    return {
        "backgroundColor": "transparent",
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "grid": {"left": 120, "right": 20, "top": 10, "bottom": 20},
        "xAxis": {
            "type": "value",
            "axisLabel": {"color": "#64748b"},
            "splitLine": {"lineStyle": {"color": "#282828"}},
        },
        "yAxis": {
            "type": "category",
            "data": labels,
            "axisLabel": {"color": "#94a3b8", "fontSize": 11},
            "axisLine": {"show": False},
            "axisTick": {"show": False},
        },
        "series": [
            {
                "type": "bar",
                "data": totals,
                "itemStyle": {"color": "#ffa500", "borderRadius": [0, 4, 4, 0]},
                "barWidth": "60%",
            }
        ],
    }


def sankey_chart_config(
    nodes: list[dict[str, str]],
    links: list[dict[str, str | int]],
    cut_names: bool = False,
) -> Context:
    """ECharts: the user flow between screens. `cut_names`: a website's paths can be long."""
    return {
        "backgroundColor": "transparent",
        "tooltip": {"trigger": "item", "triggerOn": "mousemove"},
        "series": [
            {
                "type": "sankey",
                "layout": "none",
                "emphasis": {"focus": "adjacency"},
                "nodeAlign": "left",
                "orient": "horizontal",
                "draggable": True,
                # {b} is the node's name; a node with an id would show the id.
                "label": {
                    "color": "#e2e8f0",
                    "fontSize": 12,
                    "formatter": "{b}",
                    **({"width": 200, "overflow": "truncate"} if cut_names else {}),
                },
                "lineStyle": {"color": "gradient", "curveness": 0.5, "opacity": 0.4},
                "itemStyle": {"borderWidth": 0},
                "data": nodes,
                "links": links,
            }
        ],
    }


def _heatmap_axis(
    screens: list[str], name: str, name_gap: int, *, rotate: bool, cut_names: bool
) -> Context:
    label: Context = {"color": "#94a3b8", "fontSize": 11, "interval": 0}
    if cut_names:
        label |= {"width": 120, "overflow": "truncate"}
    if rotate:
        label["rotate"] = 45
    return {
        "type": "category",
        "data": screens,
        "axisLabel": label,
        "axisTick": {"show": False},
        "axisLine": {"show": False},
        "splitLine": {"show": False},
        "name": name,
        "nameLocation": "center",
        "nameGap": name_gap,
        "nameTextStyle": {"color": "#64748b", "fontSize": 12},
    }


def transition_heatmap_config(
    screens: list[str],
    cells: list[list[int]],
    max_count: int,
    cut_names: bool = False,
) -> Context:
    """ECharts: screen-to-screen transition counts, from-screen rows by to-screen columns."""
    return {
        "backgroundColor": "transparent",
        "tooltip": {"position": "top"},
        "grid": {"top": 10, "bottom": 80, "left": 140, "right": 20},
        "xAxis": _heatmap_axis(screens, "To", 65, rotate=True, cut_names=cut_names),
        "yAxis": _heatmap_axis(screens, "From", 125, rotate=False, cut_names=cut_names),
        "visualMap": {
            "min": 0,
            "max": max_count,
            "calculable": False,
            "show": True,
            "orient": "horizontal",
            "right": 20,
            "top": 0,
            "itemWidth": 12,
            "itemHeight": 80,
            "textStyle": {"color": "#94a3b8", "fontSize": 10},
            "inRange": {"color": HEATMAP_COLORS},
        },
        "series": [
            {
                "type": "heatmap",
                "data": cells,
                "label": {"show": True, "color": "#e2e8f0", "fontSize": 11},
                "emphasis": {
                    "itemStyle": {
                        "shadowBlur": 10,
                        "shadowColor": "rgba(255, 165, 0, 0.3)",
                    }
                },
                "itemStyle": {"borderWidth": 2, "borderColor": "#121212"},
            }
        ],
    }


def distribution_rows(distribution: dict[str, Context]) -> list[Context]:
    """An operation's distribution bar: the categories with a share, each with its colour."""
    return [
        {
            "category": category,
            "count": share["count"],
            "percentage": share["percentage"],
            "bar_class": CATEGORY_BAR_CLASSES.get(category, "bg-surface-20"),
            "dot_class": CATEGORY_BAR_CLASSES.get(category, ""),
        }
        for category, share in distribution.items()
        if share["percentage"] > 0
    ]


def cookie_app_id(request: Request) -> str | None:
    """The app the nav selector's cookie names. The cookie holds the id percent-encoded (an app_id
    can carry any character; a cookie value only a few), so it is decoded here; a value that
    decodes to a NUL byte, which no query takes, names no app."""
    value = unquote(request.cookies.get(APP_CONTEXT_COOKIE, ""))
    return None if not value or "\x00" in value else value


def selected_app_id(request: Request, app_id: TextFilter = None) -> str | None:
    """The app a dashboard page is scoped to: ?app_id= first, then the nav selector's cookie. An
    empty ?app_id= says All Apps, as an All Apps page's own links do: the cookie is every tab's, and
    a switch in another one must not change what this page shows."""
    if "app_id" in request.query_params or ALL_APPS_PARAM in request.query_params:
        return app_id
    return cookie_app_id(request)


def page_app_id(request: Request) -> str:
    """The app of the page an htmx request was sent from (HX-Current-URL): the last ?app_id= in its
    URL, else the cookie's; "" is All Apps."""
    try:
        query = urlsplit(request.headers.get("hx-current-url", "")).query
    except ValueError:  # a malformed bracketed host, which no browser sends
        query = ""
    sent = parse_qsl(query, keep_blank_values=True)
    named = [v for k, v in sent if k == "app_id"]
    if named:
        return named[-1]
    if any(k == ALL_APPS_PARAM for k, _ in sent):
        return ""
    return cookie_app_id(request) or ""


def switch_app_response(request: Request, current_url: str, app_id: str) -> Response:
    """The nav app selector's answer: set (or clear) the app cookie, and send htmx back to the page
    it was on (HX-Current-URL) minus any ?app_id= or ?all_apps= (which would override the new cookie), ?page=
    (the old app's page number) and a website's filters.
    Server-driven; no reload in the client (luxarch --playbook hypermedia)."""
    overview = request.app.url_path_for("dashboard.overview.page")
    try:
        current = urlsplit(current_url)
    except ValueError:
        # A header the browser never sends (a malformed bracketed host): no page to return to.
        current = urlsplit("")
    path = current.path if current.path.startswith("/") else overview
    # An explicit ?app_id= would override the new cookie, and the page number and a website's
    # filters belong to the app being left: the new app starts on its first page, unfiltered.
    dropped = ("app_id", ALL_APPS_PARAM, "page", *WEB_FILTERS)
    query = [(k, v) for k, v in parse_qsl(current.query) if k not in dropped]
    target = safe_redirect_target(
        f"{path}?{urlencode(query)}" if query else path, overview
    )
    response = Response(status_code=204, headers={"HX-Redirect": target})
    if app_id:
        response.set_cookie(
            APP_CONTEXT_COOKIE,
            quote(app_id, safe=""),
            max_age=86400 * 30,
            secure=True,
            httponly=True,
            samesite="lax",
        )
    else:
        response.delete_cookie(APP_CONTEXT_COOKIE)
    return response


def _canonical_uuid(value: str) -> str | None:
    """The canonical text of a UUID in any form Python reads (braces, urn:uuid:, no dashes), or
    None. The database driver takes only the canonical form."""
    try:
        return str(UUID(value))
    except ValueError:
        return None


def route_url(
    request: Request, route: str, query: dict[str, Any] | None = None, **params: str
) -> str:
    """A route's PATH resolved by name, plus an encoded query with None values dropped: an empty
    app_id is All Apps, not "no filter" (luxarch --playbook url-in-view). A path, not an absolute URL:
    behind the proxy the request scheme can read http, and an http:// link inside the https dashboard
    is blocked."""
    # Path values are SDK input (user ids, session ids, property keys): percent-encode them, so a
    # "?" or "#" stays part of the value and a "/" reaches the route's {…:sdkid} parameter.
    path = request.app.url_path_for(
        route, **{k: quote(v, safe="") for k, v in params.items()}
    )
    kept = {k: v for k, v in (query or {}).items() if v is not None}
    return f"{path}?{urlencode(kept)}" if kept else path


def panel_url(
    request: Request, route: str, id_name: str, id_value: str | None, app_id: str | None
) -> str | None:
    """A user, session or visit panel link scoped to `app_id`, or None when no link can reach the
    row: the id is a dot segment (a browser rewrites `/user/..`), or the id has nothing visible (a
    link with no label is nothing to click), or the row's app is the empty string or too long for a
    URL (dropped from the link, the panel would show another app's row under this one's). A row with
    no link shows its id as text."""
    if id_value is None or blank(id_value) or id_value in (".", "..") or app_id == "":
        return None
    if app_id is None:
        return route_url(request, route, None, **{id_name: id_value})
    if len(quote(app_id, safe="")) > MAX_ENCODED_APP_ID:
        return None
    return route_url(request, route, {"app_id": app_id}, **{id_name: id_value})


class DashboardViewService:
    def __init__(self, db: AsyncSession, request: Request) -> None:
        self._core = AnalyticsCoreService(db)
        self._request = request

    def _path(
        self, route: str, query: dict[str, Any] | None = None, **params: str
    ) -> str:
        return route_url(self._request, route, query, **params)

    def _panel_url(
        self, route: str, id_name: str, id_value: str | None, app_id: str | None
    ) -> str | None:
        return panel_url(self._request, route, id_name, id_value, app_id)

    def _user_panel_url(self, user_id: str | None, app_id: str | None) -> str | None:
        return self._panel_url(
            "dashboard.users.profile_panel", "user_id", user_id, app_id
        )

    def _session_panel_url(
        self, session_id: str | None, app_id: str | None
    ) -> str | None:
        return self._panel_url(
            "dashboard.sessions.detail_panel", "session_id", session_id, app_id
        )

    def _event_row(self, event: EventInDB) -> Context:
        """One event as a list row: the event plus its panel links, resolved here."""
        return {
            "event": event,
            "user_url": self._user_panel_url(event.user_id, event.app_id),
            "session_url": self._session_panel_url(event.session_id, event.app_id),
            "detail_url": self._path(
                "dashboard.events.detail_panel", event_id=str(event.id)
            ),
        }

    def _detail_urls(self, ids: Iterable[object]) -> dict[str, str]:
        return {
            str(i): self._path("dashboard.events.detail_panel", event_id=str(i))
            for i in ids
        }

    @staticmethod
    def _pill_filters(app_id: str | None, **filters: str | None) -> dict[str, str]:
        """The filters a time pill carries to the page it reloads: the app, always (empty is All
        Apps), and the others that are set."""
        return {"app_id": app_id or "", **{k: v for k, v in filters.items() if v}}

    def _filtered(self, app_id: str | None, hours: int, data: Context) -> Context:
        """A page's data plus the filters it echoes back into its time pills and app scope."""
        return {
            "app_id": app_id,
            "hours": hours,
            "pill_filters": self._pill_filters(app_id=app_id),
            **data,
        }

    def _page(
        self, area: str, app_id: str | None, hours: int, data: Context
    ) -> Context:
        """A dashboard page's context: its filtered data plus `content_url`, the fragment its time
        pills reload (the page's own `dashboard.<area>.content` route), and `page_url`, the page
        itself: a pill puts the window it chose in the address bar."""
        return {
            **self._filtered(app_id, hours, data),
            "content_url": self._path(f"dashboard.{area}.content"),
            "page_url": self._path(f"dashboard.{area}.page"),
        }

    # ── Nav ──────────────────────────────────────────────────────────────

    async def apps_dropdown_context(self, request: Request) -> Context:
        with create_service_span("DashboardViewService", "apps_dropdown_context"):
            apps = await self._core.get_apps_for_dropdown()
            ids = [a["app_id"] for a in apps]
            current = page_app_id(request)
            # The page's app is listed even when it was deleted or has no events: a select with no
            # selected option shows its first, "All Apps", over a page that is filtered.
            if current and current not in ids:
                ids.append(current)
            return {
                "options": [{"value": "", "label": "All Apps"}]
                + [{"value": app_id, "label": app_id} for app_id in ids],
                "current_app_id": current,
                "set_context_url": self._path("system.set_app_context"),
            }

    # ── Overview ─────────────────────────────────────────────────────────

    async def overview_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "overview_context", app_id=app_id
        ):
            stats = await self._core.get_stats_overview(app_id=app_id, hours=hours)
            scope = {"hours": hours, "app_id": app_id or ""}
            urls = {
                "timeline": self._path("dashboard.overview.timeline", scope),
                "event_types": self._path("dashboard.overview.event_types", scope),
                "top_screens": self._path("dashboard.overview.top_screens", scope),
                "recent_events": self._path("dashboard.events.content", scope),
            }
            total = stats["total_events"]
            top_events = [
                {
                    "name": e["name"],
                    "count": e["count"],
                    "url": self._path(
                        "dashboard.events.page", {"event_name": e["name"], **scope}
                    ),
                    "pct": round(e["count"] / total * 100, 1) if total else 0,
                }
                for e in stats["top_events"]
            ]
            return self._page(
                "overview",
                app_id,
                hours,
                {
                    **stats,
                    "top_events": top_events,
                    "event_type_count": await self._core.count_event_types(
                        app_id, hours
                    ),
                    # hours=0 is "All": a per-hour rate over an unbounded window means nothing.
                    "events_per_hour": round(total / hours, 1) if hours > 0 else None,
                    "urls": urls,
                },
            )

    async def timeline_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "timeline_context", app_id=app_id
        ):
            points = await self._core.get_timeline_data(app_id=app_id, hours=hours)
            counts = [p["count"] for p in points]
            return {
                "timeline_counts": counts,
                "timeline_chart_config": timeline_chart_config(
                    [p["hour"] for p in points], counts
                ),
            }

    async def event_types_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "event_types_context", app_id=app_id
        ):
            stats = await self._core.get_stats_overview(app_id=app_id, hours=hours)
            pie_data = [
                {"name": friendly_name(e["name"]), "value": e["count"]}
                for e in stats["top_events"]
            ]
            return {
                "pie_data": pie_data,
                "event_types_chart_config": event_types_chart_config(pie_data),
            }

    async def top_screens_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "top_screens_context", app_id=app_id
        ):
            features = await self._core.get_feature_analytics(
                app_id=app_id, hours=hours
            )
            # The ten busiest screens, busiest at the top: ECharts draws a category axis
            # bottom-up, so the lists run least-busy first.
            top = list(reversed(features["screens"][:TOP_SCREENS_CHARTED]))
            bar_data = [s["total"] for s in top]
            return {
                "bar_data": bar_data,
                "top_screens_chart_config": top_screens_chart_config(
                    [friendly_name(s["name"]) for s in top], bar_data
                ),
            }

    # ── Events ───────────────────────────────────────────────────────────

    async def events_context(
        self,
        app_id: str | None,
        event_name: str | None,
        hours: int,
        page: int,
        search_q: str | None = None,
    ) -> Context:
        """The events list: a text search shows one page of matches, otherwise the paged list.
        Page state is built ONCE here (build_pagination); the template only renders it."""
        with create_service_span(
            "DashboardViewService", "events_context", app_id=app_id
        ):
            if search_q:
                events = await self._core.search_events(
                    query=search_q,
                    limit=SEARCH_LIMIT,
                    app_id=app_id,
                    hours=hours,
                    event_name=event_name,
                )
                pagination = build_pagination(
                    page=1, total=len(events), per_page=SEARCH_LIMIT
                )
            else:
                events, pagination = await fetch_page(
                    partial(
                        self._core.get_filtered_events,
                        app_id=app_id,
                        event_name=event_name,
                        hours=hours,
                    ),
                    page=page,
                    per_page=EVENTS_PER_PAGE,
                )
            # The App column only when the list spans every app.
            columns: list[str | dict[str, str]] = [] if app_id else ["App"]
            columns += ["Event", "User", "Session", "Device", "OS", "Key Data", "Time"]
            columns.append({"label": "", "class": "w-12"})
            return {
                "app_id": app_id,
                "hours": hours,
                "pagination": pagination,
                "columns": columns,
                "event_name": event_name,
                "search_q": search_q,
                "pill_filters": self._pill_filters(
                    app_id=app_id, event_name=event_name
                ),
                # Page links go to the full events PAGE (it takes ?page= and the same filters); the
                # content route is an HTMX fragment and must not be navigated to.
                "pagination_base_url": self._path("dashboard.events.page"),
                # The fragment the filter form and the time pills reload the list from.
                "content_url": self._path("dashboard.events.content"),
                "page_url": self._path("dashboard.events.page"),
                "query_params": {
                    "hours": str(hours),
                    **({"app_id": app_id} if app_id else {ALL_APPS_PARAM: "1"}),
                    **({"event_name": event_name} if event_name else {}),
                },
                "rows": [self._event_row(e) for e in events],
            }

    def events_address(
        self,
        app_id: str | None,
        event_name: str | None,
        hours: int,
        search_q: str | None,
    ) -> dict[str, str]:
        """The headers that put the events list's filters, the typed ones included, in the address
        bar: for a swap of the events page's own list, never for the list the overview loads."""
        with create_service_span(
            "DashboardViewService", "events_address", app_id=app_id
        ):
            if self._request.headers.get("hx-target") != "page-content":
                return {}
            query = {
                "hours": hours,
                "app_id": app_id or "",
                "event_name": event_name,
                "search_q": search_q,
            }
            return {"HX-Replace-Url": self._path("dashboard.events.page", query)}

    async def event_detail_context(self, event_id: str) -> Context:
        with create_service_span(
            "DashboardViewService", "event_detail_context", event_id=event_id
        ):
            canonical = _canonical_uuid(event_id)
            if canonical is None:
                # Not an event id at all: not found, not a database error.
                raise HTTPException(status_code=404, detail="Event not found")
            event = await self._core.get_event_by_id(canonical)
            if not event:
                raise HTTPException(status_code=404, detail="Event not found")
            return {"event": event}

    # ── Analytics pages (page and its swappable content share one context) ───

    async def devices_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "devices_context", app_id=app_id
        ):
            data = await self._core.get_device_analytics(app_id=app_id, hours=hours)
            devices, events = data["unique_devices"], data["total_events"]
            testflight = data["testflight_vs_appstore"]
            installs = testflight["testflight"] + testflight["appstore"]
            return self._page(
                "devices",
                app_id,
                hours,
                {
                    **data,
                    "insights": _with_variants(
                        data["insights"], DEVICE_INSIGHT_VARIANTS
                    ),
                    "events_per_device": round(events / devices, 1) if devices else 0,
                    "testflight_pct": round(
                        testflight["testflight"] / installs * 100, 1
                    )
                    if installs
                    else 0,
                },
            )

    async def errors_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "errors_context", app_id=app_id
        ):
            data = await self._core.get_error_analytics(app_id=app_id, hours=hours)
            points = data["error_timeline"]
            return self._page(
                "errors",
                app_id,
                hours,
                {
                    **data,
                    "error_timeline_chart_config": error_timeline_chart_config(
                        [p["hour"] for p in points], [p["count"] for p in points]
                    ),
                },
            )

    async def performance_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "performance_context", app_id=app_id
        ):
            data = await self._core.get_performance_analytics(
                app_id=app_id, hours=hours
            )
            summary = data.get("performance_summary") or {}
            threshold_cards = [
                {
                    "category": category,
                    "threshold": threshold,
                    "classes": CATEGORY_CARD_CLASSES.get(category, ""),
                }
                for category, threshold in summary.get(
                    "performance_thresholds", {}
                ).items()
            ]
            operations = [
                {
                    **op,
                    "distribution_rows": distribution_rows(
                        op["performance_distribution"]
                    ),
                }
                for op in data["operations"]
            ]
            return self._page(
                "performance",
                app_id,
                hours,
                {
                    **data,
                    "operations": operations,
                    "threshold_cards": threshold_cards,
                    "insights": _with_variants(
                        data["insights"], PERFORMANCE_INSIGHT_VARIANTS
                    ),
                },
            )

    async def features_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "features_context", app_id=app_id
        ):
            data = await self._core.get_feature_analytics(app_id=app_id, hours=hours)
            return self._page("features", app_id, hours, data)

    async def feedback_context(self, app_id: str | None, hours: int) -> Context:
        with create_service_span(
            "DashboardViewService", "feedback_context", app_id=app_id
        ):
            data = await self._core.get_feedback_analytics(app_id=app_id, hours=hours)
            rows = [
                {
                    "event": fb,
                    "detail_url": self._path(
                        "dashboard.events.detail_panel", event_id=str(fb.id)
                    ),
                }
                for fb in data["recent_feedback"]
            ]
            return self._page(
                "feedback", app_id, hours, {**data, "feedback_rows": rows}
            )

    async def journey_context(
        self, app_id: str | None, query: WebQuery, kind: AppKind | None = None
    ) -> Context:
        """Journeys need one app: a cross-app Sankey flow is meaningless. A website's takes the
        dates and filters of its Web page."""
        hours = query.hours
        with create_service_span(
            "DashboardViewService", "journey_context", app_id=app_id
        ):
            if not app_id:
                return self._page("journey", app_id, hours, {"requires_app": True})
            website = (
                WebPageAddress(self._request, app_id, query)
                if kind is AppKind.WEB
                else None
            )
            data = await self._core.get_user_journey_analytics(
                app_id=app_id,
                hours=hours,
                selection=web_selection(website, app_id) if website else None,
            )
            words = WEBSITE_WORDS if kind is AppKind.WEB else MOBILE_WORDS
            # The heatmap grows a row per screen; its height is layout data the view decides.
            heatmap = data["transition_heatmap"]
            heatmap_height = 80 + 32 * len(heatmap["screens"])
            flows = data["button_flows"]
            busiest = flows[0][2] if flows else 1
            flow_rows = [
                {
                    "screen": screen or "",
                    "button": button,
                    "count": count,
                    "strength": round(count / busiest * 100, 1),
                }
                for screen, button, count in flows
            ]
            screen_cards = [
                {
                    "name": screen,
                    "visits": visits,
                    "features": data["screen_details"][screen]["features"],
                }
                for screen, visits in data["popular_screens"]
            ]
            total = data["total_interactions"]
            return self._page(
                "journey",
                app_id,
                hours,
                {
                    **data,
                    **(web_page_context(website, "journey") if website else {}),
                    "requires_app": False,
                    "words": words,
                    "dwell_columns": [
                        words["screen"],
                        *(
                            {"label": label, "class": "text-right"}
                            for label in (words["seen"], "Avg Time", "Median", "Max")
                        ),
                    ],
                    "heatmap_height": heatmap_height,
                    # charts.js builds the cell tooltip as HTML from these, and a screen name is
                    # whatever any DSN holder sent: the text of each, escaped. The axes keep the
                    # raw names (ECharts draws them as canvas text).
                    "heatmap_tooltip_screens": [
                        html.escape(s) for s in heatmap["screens"]
                    ],
                    "heatmap_chart_config": transition_heatmap_config(
                        heatmap["screens"],
                        heatmap["data"],
                        max((d[2] for d in heatmap["data"]), default=1),
                        cut_names=kind is AppKind.WEB,
                    ),
                    "sankey_chart_config": sankey_chart_config(
                        data["sankey_data"]["nodes"],
                        data["sankey_data"]["links"],
                        cut_names=kind is AppKind.WEB,
                    )
                    if data.get("sankey_data")
                    else None,
                    "flow_rows": flow_rows,
                    "screen_cards": screen_cards,
                    # hours=0 is "All": a per-hour rate over an unbounded window means nothing.
                    "interactions_per_hour": round(total / hours, 1)
                    if hours > 0
                    else None,
                },
            )

    # ── Explorer ─────────────────────────────────────────────────────────

    async def explorer_context(
        self, app_id: str | None, hours: int, event_name: str | None
    ) -> Context:
        with create_service_span(
            "DashboardViewService", "explorer_context", app_id=app_id
        ):
            data = await self._core.get_metadata_analysis(
                app_id=app_id, hours=hours, event_name=event_name
            )
            scope = {"hours": hours, "app_id": app_id or ""}

            def key_url(key: str) -> str | None:
                """The key's panel, or None for a dot segment, which a browser rewrites, and for a
                key with nothing visible to click."""
                if key in (".", "..") or blank(key):
                    return None
                return self._path("dashboard.explorer.key_panel", scope, key_name=key)

            total = data["total_events"]
            key_rows = [
                {
                    "key": key,
                    "count": count,
                    "pct": round(count / total * 100, 1) if total else 0,
                    "types": data["key_types"][key],
                    "examples": data["key_examples"][key][:KEY_EXAMPLES_SHOWN],
                    "url": key_url(key),
                }
                for key, count in data["most_common_keys"]
            ]
            patterns = [
                {
                    "name": name,
                    "count": pattern["count"],
                    "key_count": pattern["key_count"],
                    "keys": [
                        {"key": k, "url": key_url(k)} for k in pattern["json_keys"]
                    ],
                    "examples": pattern["examples"],
                }
                for name, pattern in data["event_patterns"].items()
            ]
            occurrences = sum(count for _, count in data["most_common_keys"])
            return {
                **self._page("explorer", app_id, hours, data),
                "event_name": event_name,
                "pill_filters": self._pill_filters(
                    app_id=app_id, event_name=event_name
                ),
                "key_rows": key_rows,
                "patterns": patterns,
                "avg_keys": round(occurrences / total, 1) if total else 0,
            }

    async def key_deep_dive_context(
        self, key_name: str, app_id: str | None, hours: int
    ) -> Context:
        with create_service_span(
            "DashboardViewService", "key_deep_dive_context", app_id=app_id
        ):
            data = await self._core.get_key_deep_dive(
                key_name, app_id=app_id, hours=hours
            )
            total = data["total_occurrences"]
            value_rows = [
                {
                    "value": value,
                    "count": count,
                    "pct": round(count / total * 100, 1) if total else 0,
                }
                for value, count in data["top_values"]
            ]
            return self._filtered(app_id, hours, {**data, "value_rows": value_rows})

    # ── Slider panels ────────────────────────────────────────────────────

    async def user_profile_context(self, user_id: str, app_id: str | None) -> Context:
        with create_service_span(
            "DashboardViewService",
            "user_profile_context",
            user_id=user_id,
            app_id=app_id,
        ):
            profile = await self._core.get_user_profile(user_id, app_id)
            sessions = [
                {
                    **s,
                    "url": self._session_panel_url(s["session_id"], s["app_id"]),
                    "types_shown": s["event_types"][:SESSION_TYPES_SHOWN],
                    "types_more": max(0, len(s["event_types"]) - SESSION_TYPES_SHOWN),
                }
                for s in profile["sessions"]
            ]
            first, last = profile.get("first_seen"), profile.get("last_seen")
            # With no app selected the totals span every app: the panel says so and names the app
            # on each session, device and error row.
            return {
                **profile,
                "sessions": sessions,
                "all_apps": not app_id,
                # Calendar days, counting both ends: seen once is one day active.
                "days_active": (last.date() - first.date()).days + 1
                if first and last
                else None,
            }

    async def session_detail_context(
        self, session_id: str, app_id: str | None
    ) -> Context:
        """A session id is app-chosen, so the panel needs the app: with none selected it asks for
        one. A session with no events renders the empty state, not a stats grid of values the
        core never computed (it returns only the id for an empty session)."""
        with create_service_span(
            "DashboardViewService",
            "session_detail_context",
            session_id=session_id,
            app_id=app_id,
        ):
            if not app_id:
                return {
                    "session_id": session_id,
                    "requires_app": True,
                    "has_data": False,
                    "user_url": None,
                }
            detail = await self._core.get_session_detail(session_id, app_id)
            user_url = self._user_panel_url(detail.get("user_id"), app_id)
            return {
                **detail,
                "requires_app": False,
                "has_data": bool(detail["events"]),
                "user_url": user_url,
            }
