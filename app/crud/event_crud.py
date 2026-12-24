"""Event CRUD — all event table queries."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Float,
    Integer,
    Row,
    Text,
    and_,
    case,
    cast,
    column,
    desc,
    func,
    literal,
    null,
    select,
    text,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import ScalarSelect, Subquery

from app.db.soft_delete import INCLUDE_DELETED
from app.models.app_model import App
from app.models.event_model import Event

# A WHERE clause as built by time_conditions(): SQLAlchemy boolean predicates, AND-ed by callers.
Conditions = list[ColumnElement[bool]]

# Newest first. A batch's events share one received_at, so its events are ordered by their own time,
# then by id: without a total order a page boundary inside a batch repeats one row and loses another.
NEWEST_FIRST = (
    Event.received_at.desc(),
    Event.timestamp.desc(),
    Event.id.desc(),
)

# A client names its own operations and screens, so a table of them shows the busiest.
OPERATIONS_SHOWN = 100
DWELL_SCREENS_SHOWN = 50

# A session is measured between the device's own times, and a clock set back mid-session (to 2001,
# say) makes one of years. One longer than this is left out of the averages.
LONGEST_SESSION_HOURS = 24

# The explorer reads this much of an event: a client chooses how many properties it sends and how
# long each is, and the analysis runs on the one event loop.
EXPLORED_KEYS_PER_EVENT = 200
EXPLORED_KEY_BYTES = 255
EXPLORED_VALUE_LENGTH = 200


def _has_value(expr: ColumnElement[str]) -> ColumnElement[bool]:
    """A JSONB property that carries a value: present, not JSON null, not an empty string.
    One rule for every property aggregate, so a panel's totals and its rows agree."""
    return and_(expr.isnot(None), expr != "")


def _has_device() -> ColumnElement[bool]:
    """An event that names a device: ingest treats a missing or empty device id as none."""
    return and_(Event.device_id.isnot(None), Event.device_id != "")


def _latest_sent(
    column: InstrumentedAttribute[str | None], user_id: str, installs: Subquery
) -> ScalarSelect[str | None]:
    """For each install row of `installs` (app_id, device_id), the latest value the user's events
    sent for `column`, in the order the devices upsert applies them: by arrival (received_at, one
    value per batch, so the batch that arrived last wins, whatever its events' times), then within
    a batch by event time, then by event id. A later event that did not send the value keeps the
    earlier one. One indexed LIMIT 1 per install, on (app_id, device_id, received_at)."""
    return (
        select(column)
        .where(
            Event.app_id == installs.c.app_id,
            Event.device_id == installs.c.device_id,
            Event.user_id == user_id,
            column.isnot(None),
        )
        .order_by(Event.received_at.desc(), Event.timestamp.desc(), Event.id.desc())
        .limit(1)
        .scalar_subquery()
    )


class EventWriteCRUD:
    """Write operations for events."""

    async def bulk_insert(
        self, db: AsyncSession, rows: list[dict[str, Any]]
    ) -> set[str]:
        """Insert the rows; one whose (app_id, client_event_id) is already stored is skipped.
        Returns the ids of the rows actually inserted."""
        if not rows:
            return set()
        stmt = (
            pg_insert(Event)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["app_id", "client_event_id"],
                index_where=Event.client_event_id.isnot(None),
            )
            .returning(Event.id)
        )
        result = await db.execute(stmt)
        return {str(row_id) for row_id in result.scalars().all()}


class EventCRUD:
    """All database queries against the events table."""

    # ── Counts ────────────────────────────────────────────────────────────

    async def count(self, db: AsyncSession, conditions: Conditions) -> int:
        result = await db.execute(
            select(func.count(Event.id)).where(and_(true(), *conditions))
        )
        return result.scalar() or 0

    async def count_unique_users(self, db: AsyncSession, conditions: Conditions) -> int:
        result = await db.execute(
            select(func.count(func.distinct(Event.user_id))).where(
                and_(true(), *conditions)
            )
        )
        return result.scalar() or 0

    async def count_unique_devices(
        self, db: AsyncSession, conditions: Conditions
    ) -> int:
        result = await db.execute(
            select(func.count(func.distinct(Event.device_id))).where(
                and_(true(), *conditions), _has_device()
            )
        )
        return result.scalar() or 0

    # ── Reads ─────────────────────────────────────────────────────────────

    async def get_by_id(self, db: AsyncSession, event_id: str) -> Event | None:
        result = await db.execute(select(Event).where(Event.id == event_id))
        return result.scalar_one_or_none()

    async def get_filtered(
        self,
        db: AsyncSession,
        *,
        skip: int,
        limit: int,
        app_id: str | None = None,
        event_name: str | None = None,
        user_id: str | None = None,
        hours: int = 24,
    ) -> tuple[list[Event], int]:
        """Returns (events, total_count)."""
        # time_conditions: hours=0 is "All" (it read "the last 0 hours", an always-empty list).
        conditions = self.time_conditions(hours, app_id)
        if event_name:
            conditions.append(Event.name.icontains(event_name, autoescape=True))
        if user_id:
            conditions.append(Event.user_id == user_id)
        where = and_(true(), *conditions)
        total = (
            await db.execute(select(func.count(Event.id)).where(where))
        ).scalar() or 0
        query = (
            select(Event).where(where).order_by(*NEWEST_FIRST).limit(limit).offset(skip)
        )
        result = await db.execute(query)
        return list(result.scalars().all()), total

    async def search(
        self,
        db: AsyncSession,
        query_str: str,
        limit: int = 50,
        app_id: str | None = None,
        hours: int = 0,
        event_name: str | None = None,
    ) -> list[Event]:
        """Events matching the text, newest first, within the app and time window of
        `time_conditions` (no app: every app; hours=0: all time) and the event-name filter the
        list beside it applies."""
        match = Event.name.icontains(query_str, autoescape=True)
        conditions = self.time_conditions(hours, app_id)
        if event_name:
            conditions.append(Event.name.icontains(event_name, autoescape=True))
        q = (
            select(Event)
            .where(and_(true(), *conditions), match)
            .order_by(*NEWEST_FIRST)
            .limit(limit)
        )
        result = await db.execute(q)
        return list(result.scalars().all())

    # ── Aggregations ──────────────────────────────────────────────────────

    async def top_event_names(
        self, db: AsyncSession, conditions: Conditions, limit: int = 10
    ) -> list[dict[str, Any]]:
        query = (
            select(Event.name, func.count(Event.id).label("count"))
            .where(and_(true(), *conditions))
            .group_by(Event.name)
            .order_by(desc("count"))
            .limit(limit)
        )
        result = await db.execute(query)
        return [{"name": row.name, "count": row.count} for row in result.all()]

    async def count_event_names(self, db: AsyncSession, conditions: Conditions) -> int:
        result = await db.execute(
            select(func.count(func.distinct(Event.name))).where(
                and_(true(), *conditions)
            )
        )
        return result.scalar() or 0

    async def count_by_column[T](
        self,
        db: AsyncSession,
        column: InstrumentedAttribute[T | None],
        conditions: Conditions,
        limit: int = 20,
    ) -> list[tuple[T, int]]:
        """GROUP BY a promoted column. Returns [(value, count)], NULLs excluded."""
        query = (
            select(column, func.count().label("cnt"))
            .where(and_(true(), *conditions), column.isnot(None))
            .group_by(column)
            .order_by(desc("cnt"))
            .limit(limit)
        )
        result = await db.execute(query)
        return [(value, count) for value, count in result.all() if value is not None]

    async def count_by_property(
        self, db: AsyncSession, key: str, conditions: Conditions, limit: int = 20
    ) -> list[tuple[Any, int]]:
        """GROUP BY a JSONB properties key. Returns [(value, count)]; a JSON null or "" is no value."""
        prop_expr = Event.properties[key].astext
        query = (
            select(prop_expr.label("val"), func.count().label("cnt"))
            .where(and_(true(), *conditions), _has_value(prop_expr))
            .group_by(prop_expr)
            .order_by(desc("cnt"))
            .limit(limit)
        )
        result = await db.execute(query)
        return [(row[0], row[1]) for row in result.all()]

    async def get_by_names(
        self,
        db: AsyncSession,
        names: list[str],
        conditions: Conditions,
        limit: int = 2000,
    ) -> list[Event]:
        """The newest events with one of `names`, newest first."""
        query = (
            select(Event)
            .where(and_(true(), *conditions), Event.name.in_(names))
            .order_by(*NEWEST_FIRST)
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    # ── Timeline ──────────────────────────────────────────────────────────

    # Fixed-width buckets are binned from midnight UTC, so a 6-hour bucket is 00/06/12/18.
    _BIN_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)
    _BIN_STRIDES = {
        "5min": timedelta(minutes=5),
        "30min": timedelta(minutes=30),
        "6hour": timedelta(hours=6),
    }
    _TRUNC_UNITS = {"1hour": "hour", "1day": "day", "1week": "week", "1month": "month"}

    @classmethod
    def _bucket_expression(cls, bucket_key: str) -> ColumnElement[datetime]:
        """The start of the timeline bucket each event falls in, built from SQLAlchemy constructs
        with every unit and stride a bound value, so no SQL is text (fw.no_dynamic_column_sort)."""
        if bucket_key in cls._BIN_STRIDES:
            return func.date_bin(
                literal(cls._BIN_STRIDES[bucket_key]),
                Event.received_at,
                literal(cls._BIN_ORIGIN),
            )
        if bucket_key in cls._TRUNC_UNITS:
            return func.date_trunc(
                cls._TRUNC_UNITS[bucket_key], Event.received_at, "UTC"
            )
        raise ValueError(f"Invalid bucket key: {bucket_key}")

    async def timeline_buckets(
        self, db: AsyncSession, bucket_key: str, conditions: Conditions
    ) -> list[Row[datetime, int]]:
        """(bucket start, event count) per bucket, oldest first."""
        bucket = self._bucket_expression(bucket_key).label("bucket")
        query = (
            select(bucket, func.count(Event.id).label("count"))
            .where(and_(true(), *conditions))
            .group_by(bucket)
            .order_by(bucket)
        )
        result = await db.execute(query)
        return list(result.all())

    async def hourly_counts(
        self, db: AsyncSession, conditions: Conditions
    ) -> list[Row[Any]]:
        bucket = func.date_trunc("hour", Event.received_at, "UTC").label("hour")
        query = (
            select(bucket, func.count().label("cnt"))
            .where(and_(true(), *conditions))
            .group_by(bucket)
            .order_by(bucket)
        )
        result = await db.execute(query)
        return list(result.all())

    # ── Performance ───────────────────────────────────────────────────────

    @staticmethod
    def _number(key: str) -> ColumnElement[float]:
        """A property as a number when it is one (`150`, `12.5`), else NULL, which the aggregates
        skip. A metadata value is whatever the SDK sent, so a plain CAST would fail the whole page on
        one "abc", or on a fraction too long for a double. A Swift Double prints up to 17 digits."""
        raw = Event.properties[key].astext
        return case(
            (raw.regexp_match(r"^[0-9]{1,12}(\.[0-9]{1,30})?$"), cast(raw, Float)),
            else_=null(),
        )

    @staticmethod
    def _operation() -> ColumnElement[str]:
        """The operation a measurement names; one that names none, or an empty one, is "unknown"."""
        return func.coalesce(
            func.nullif(Event.properties["operation"].astext, ""), "unknown"
        )

    @classmethod
    def _duration_ms(cls) -> ColumnElement[float]:
        return cls._number("duration_ms")

    async def performance_by_operation(
        self, db: AsyncSession, conditions: Conditions
    ) -> list[Row[Any]]:
        """Performance stats of the OPERATIONS_SHOWN most measured operations (percentile_cont)."""
        duration_col = self._duration_ms()
        operation_col = self._operation()
        success_col = Event.properties["success"].astext

        query = (
            select(
                operation_col.label("operation"),
                func.count().label("total_count"),
                # No row with a success flag sums to NULL: count it as 0 successes.
                func.coalesce(
                    func.sum(func.cast(success_col == "true", Integer)), 0
                ).label("success_count"),
                func.min(duration_col).label("min_ms"),
                func.max(duration_col).label("max_ms"),
                func.avg(duration_col).label("mean_ms"),
                func.percentile_cont(0.5).within_group(duration_col).label("p50"),
                func.percentile_cont(0.75).within_group(duration_col).label("p75"),
                func.percentile_cont(0.9).within_group(duration_col).label("p90"),
                func.percentile_cont(0.95).within_group(duration_col).label("p95"),
                func.percentile_cont(0.99).within_group(duration_col).label("p99"),
            )
            .where(and_(true(), *conditions), Event.properties.has_key("duration_ms"))
            .group_by(operation_col)
            .order_by(desc("total_count"), operation_col)
            .limit(OPERATIONS_SHOWN)
        )
        return list((await db.execute(query)).all())

    async def performance_global(
        self, db: AsyncSession, conditions: Conditions
    ) -> Row[Any]:
        """Global performance percentiles across all operations."""
        duration_col = self._duration_ms()
        query = select(
            func.count().label("total"),
            func.count(func.distinct(self._operation())).label("operations"),
            func.min(duration_col).label("min"),
            func.max(duration_col).label("max"),
            func.avg(duration_col).label("mean"),
            func.percentile_cont(0.5).within_group(duration_col).label("p50"),
            func.percentile_cont(0.75).within_group(duration_col).label("p75"),
            func.percentile_cont(0.9).within_group(duration_col).label("p90"),
            func.percentile_cont(0.95).within_group(duration_col).label("p95"),
            func.percentile_cont(0.99).within_group(duration_col).label("p99"),
        ).where(and_(true(), *conditions), Event.properties.has_key("duration_ms"))
        return (await db.execute(query)).one()

    async def performance_bands(
        self,
        db: AsyncSession,
        conditions: Conditions,
        operations: Sequence[str],
        bounds: Sequence[int],
    ) -> dict[str, list[int]]:
        """{operation: how many of its measurements fall in each band}, for `operations`: up to and including each
        of the ascending `bounds` in whole milliseconds, then above the last."""
        duration = func.floor(self._duration_ms())
        operation = self._operation()
        edges = [None, *bounds, None]
        bands = [
            func.count().filter(
                duration.isnot(None),
                *([duration > low] if low is not None else []),
                *([duration <= high] if high is not None else []),
            )
            for low, high in pairwise(edges)
        ]
        query = (
            select(operation, *bands)
            .where(
                and_(true(), *conditions),
                Event.properties.has_key("duration_ms"),
                operation.in_(operations),
            )
            .group_by(operation)
        )
        return {row[0]: list(row[1:]) for row in (await db.execute(query)).all()}

    # ── Feedback ──────────────────────────────────────────────────────────

    async def feedback_summary(
        self, db: AsyncSession, conditions: Conditions
    ) -> Row[int, float | None, int]:
        """(entries with a contact email, average length in characters, premium entries). The
        length is the one the event states, else its content's."""
        stated = self._number("feedback_length")
        query = select(
            func.count().filter(_has_value(Event.properties["contact_email"].astext)),
            func.avg(
                func.coalesce(
                    stated, func.length(Event.properties["feedback_content"].astext)
                )
            ),
            func.count().filter(Event.properties["is_premium"].astext == "true"),
        ).where(and_(true(), *conditions))
        return (await db.execute(query)).one()

    # ── Apps ──────────────────────────────────────────────────────────────

    async def get_apps_with_stats(
        self, db: AsyncSession
    ) -> list[Row[str, int, int, datetime]]:
        """Get app_ids with event counts, unique users, last event."""
        query = (
            select(
                Event.app_id,
                func.count(Event.id).label("total_events"),
                func.count(func.distinct(Event.user_id)).label("unique_users"),
                func.max(Event.received_at).label("last_event"),
            )
            .group_by(Event.app_id)
            .order_by(desc(func.count(Event.id)))
        )
        # unbounded-reads: one row per app_id; ingest stores only an HMAC_KEYS key or a registered App's id
        result = await db.execute(query)
        return list(result.all())

    async def get_apps_for_dropdown(self, db: AsyncSession) -> list[Row[str, int]]:
        """App ids with their event counts for the dropdown. An app that was deleted is left out;
        an id with events and no app row (an HMAC_KEYS key) is listed."""
        deleted = select(App.app_id).where(
            App.app_id == Event.app_id, App.deleted_at.is_not(None)
        )
        # The deleted apps' ids: the subquery must see deleted rows, which the soft-delete hook hides.
        query = (
            select(Event.app_id, func.count(Event.id).label("total_events"))
            .where(~deleted.exists())
            .group_by(Event.app_id)
            .order_by(Event.app_id)
            .execution_options(**{INCLUDE_DELETED: True})
        )
        # unbounded-reads: one row per app_id; ingest stores only an HMAC_KEYS key or a registered App's id
        result = await db.execute(query)
        return list(result.all())

    async def get_button_flows(
        self, db: AsyncSession, conditions: Conditions, limit: int = 15
    ) -> list[tuple[str | None, str, int]]:
        """(screen, button, count) for the commonest screen→button taps."""
        screen_prop = Event.properties["screen"].astext
        button_prop = Event.properties["button"].astext
        query = (
            select(
                screen_prop.label("screen"),
                button_prop.label("button"),
                func.count().label("cnt"),
            )
            .where(and_(true(), *conditions), Event.properties.has_key("button"))
            .group_by(screen_prop, button_prop)
            .order_by(desc("cnt"))
            .limit(limit)
        )
        result = await db.execute(query)
        return [(r.screen, r.button, r.cnt) for r in result.all()]

    async def get_recent(
        self, db: AsyncSession, conditions: Conditions, limit: int = 10
    ) -> list[Event]:
        """Get most recent events matching conditions."""
        query = (
            select(Event)
            .where(and_(true(), *conditions))
            .order_by(*NEWEST_FIRST)
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    # ── User / Session queries ─────────────────────────────────────────
    #
    # SESSION_ORDER. What happened inside a session is ordered and measured by the events' own times
    # (`timestamp`, from one device's clock, clamped at ingest): received_at is one value for a whole
    # batch, and an offline session arrives at once. received_at, then id, break the ties. Which
    # sessions a page's window holds is still decided by received_at, like every other page.

    async def get_events_by_session(
        self,
        db: AsyncSession,
        session_id: str,
        app_id: str | None = None,
        limit: int = 200,
    ) -> list[Event]:
        """The session's first events, in the order they happened (see SESSION_ORDER)."""
        query = (
            select(Event)
            .where(Event.session_id == session_id, *self.app_conditions(app_id))
            .order_by(Event.timestamp, Event.received_at, Event.id)
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def get_session_span(
        self, db: AsyncSession, session_id: str, app_id: str | None = None
    ) -> Row[int, datetime | None, datetime | None]:
        """(event count, first event's time, last event's time) over the WHOLE session, which the
        capped event list cannot give."""
        query = select(
            func.count(Event.id),
            func.min(Event.timestamp),
            func.max(Event.timestamp),
        ).where(Event.session_id == session_id, *self.app_conditions(app_id))
        return (await db.execute(query)).one()

    async def get_user_sessions(
        self, db: AsyncSession, user_id: str, limit: int, app_id: str | None = None
    ) -> list[Row[str, str | None, int, datetime, datetime, Sequence[Any]]]:
        """The user's `limit` most recently received sessions, with the times of the first and last
        event and the event count. A session is an (app, session id) pair: apps choose their own session ids."""
        query = (
            select(
                Event.app_id,
                Event.session_id,
                func.count(Event.id).label("event_count"),
                func.min(Event.timestamp).label("first_event"),
                func.max(Event.timestamp).label("last_event"),
                func.array_agg(func.distinct(Event.name)).label("event_types"),
            )
            .where(
                Event.user_id == user_id,
                Event.session_id.isnot(None),
                *self.app_conditions(app_id),
            )
            .group_by(Event.app_id, Event.session_id)
            .order_by(desc(func.max(Event.received_at)))
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.all())

    async def get_user_devices(
        self, db: AsyncSession, user_id: str, app_id: str | None = None
    ) -> list[
        Row[
            str,
            str | None,
            str | None,
            str | None,
            str | None,
            str | None,
            int,
            datetime,
        ]
    ]:
        """The user's devices, one row per (app, device), as the profile's Devices card counts
        them: the same device id in two apps is two installs, and an install that moved to a new
        OS or app version is one. Its model, OS, version and platform are each the latest value
        THIS user's events sent, in the order the devices upsert applies them (arrival, then
        event time within a batch, then event id; see `_latest_sent`), so for an install one user
        owns the row agrees with the devices table, the install's current state. A value a later
        event did not send is kept, and another user of a shared install never shows through, as
        the per-install devices row would. An empty device id is no device, as ingest treats it."""
        installs = (
            select(
                Event.app_id,
                Event.device_id,
                func.count(Event.id).label("event_count"),
                func.max(Event.received_at).label("last_seen"),
            )
            .where(
                Event.user_id == user_id,
                _has_device(),
                *self.app_conditions(app_id),
            )
            .group_by(Event.app_id, Event.device_id)
            .subquery()
        )
        query = select(
            installs.c.app_id,
            installs.c.device_id,
            *(
                _latest_sent(column, user_id, installs).label(column.key)
                for column in (
                    Event.device_model,
                    Event.os_version,
                    Event.app_version,
                    Event.platform,
                )
            ),
            installs.c.event_count,
            installs.c.last_seen,
        ).order_by(desc(installs.c.last_seen))
        result = await db.execute(query)
        return list(result.all())

    async def get_user_summary(
        self, db: AsyncSession, user_id: str, app_id: str | None = None
    ) -> dict[str, Any]:
        """Aggregate stats for a single user. Sessions and devices are counted per (app, id), as
        the profile lists them: the same id in two apps is two."""
        query = select(
            func.count(Event.id).label("total_events"),
            func.count(func.distinct(tuple_(Event.app_id, Event.session_id)))
            .filter(Event.session_id.isnot(None))
            .label("total_sessions"),
            func.count(func.distinct(tuple_(Event.app_id, Event.device_id)))
            .filter(_has_device())
            .label("total_devices"),
            func.count(func.distinct(Event.name)).label("event_types"),
            func.min(Event.received_at).label("first_seen"),
            func.max(Event.received_at).label("last_seen"),
        ).where(Event.user_id == user_id, *self.app_conditions(app_id))
        result = (await db.execute(query)).one()
        return {
            "total_events": result.total_events,
            "total_sessions": result.total_sessions,
            "total_devices": result.total_devices,
            "event_types": result.event_types,
            "first_seen": result.first_seen,
            "last_seen": result.last_seen,
        }

    async def get_screen_transitions(
        self,
        db: AsyncSession,
        hours: int = 720,
        app_id: str | None = None,
        limit: int = 50,
    ) -> list[tuple[str, str, int]]:
        """Consecutive screen-to-screen transitions within sessions using LAG window function."""
        result = await db.execute(
            text("""
            WITH screen_events AS (
                SELECT
                    session_id,
                    properties->>'screen' AS screen,
                    LAG(properties->>'screen') OVER (
                        PARTITION BY session_id ORDER BY "timestamp", received_at, id
                    ) AS prev_screen
                FROM events
                WHERE name = 'screen_viewed'
                  AND properties->>'screen' IS NOT NULL
                  AND session_id IS NOT NULL
                  AND (:hours <= 0 OR received_at >= NOW() - make_interval(hours => :hours))
                  AND (CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id)
            )
            SELECT prev_screen, screen AS next_screen, COUNT(*) AS cnt
            FROM screen_events
            WHERE prev_screen IS NOT NULL
              AND prev_screen != screen
            GROUP BY prev_screen, screen
            ORDER BY cnt DESC
            LIMIT :limit
        """),
            {"hours": hours, "limit": limit, "app_id": app_id},
        )
        return [(r.prev_screen, r.next_screen, r.cnt) for r in result.all()]

    async def get_screen_entry_points(
        self, db: AsyncSession, hours: int = 720, app_id: str | None = None
    ) -> list[tuple[str, int]]:
        """First screen viewed per session (entry points)."""
        result = await db.execute(
            text("""
            WITH first_screens AS (
                SELECT DISTINCT ON (session_id)
                    session_id,
                    properties->>'screen' AS screen
                FROM events
                WHERE name = 'screen_viewed'
                  AND properties->>'screen' IS NOT NULL
                  AND session_id IS NOT NULL
                  AND (:hours <= 0 OR received_at >= NOW() - make_interval(hours => :hours))
                  AND (CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id)
                ORDER BY session_id, "timestamp", received_at, id
            )
            SELECT screen, COUNT(*) AS cnt
            FROM first_screens
            GROUP BY screen
            ORDER BY cnt DESC
            LIMIT 20
        """),
            {"hours": hours, "app_id": app_id},
        )
        return [(r.screen, r.cnt) for r in result.all()]

    async def get_screen_dwell_times(
        self, db: AsyncSession, hours: int = 720, app_id: str | None = None
    ) -> list[Row[Any]]:
        """Average time spent on the DWELL_SCREENS_SHOWN most visited screens (seconds between
        arriving and leaving)."""
        result = await db.execute(
            text("""
            WITH screen_events AS (
                SELECT
                    session_id,
                    properties->>'screen' AS screen,
                    "timestamp" AS event_at,
                    LEAD("timestamp") OVER (
                        PARTITION BY session_id ORDER BY "timestamp", received_at, id
                    ) AS next_event_at
                FROM events
                WHERE name = 'screen_viewed'
                  AND properties->>'screen' IS NOT NULL
                  AND session_id IS NOT NULL
                  AND (:hours <= 0 OR received_at >= NOW() - make_interval(hours => :hours))
                  AND (CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id)
            )
            SELECT
                screen,
                COUNT(*) AS visit_count,
                ROUND(AVG(EXTRACT(EPOCH FROM (next_event_at - event_at)))::numeric, 1) AS avg_seconds,
                ROUND(PERCENTILE_CONT(0.5) WITHIN GROUP (
                    ORDER BY EXTRACT(EPOCH FROM (next_event_at - event_at))
                )::numeric, 1) AS median_seconds,
                MAX(EXTRACT(EPOCH FROM (next_event_at - event_at)))::int AS max_seconds
            FROM screen_events
            WHERE next_event_at IS NOT NULL
              AND EXTRACT(EPOCH FROM (next_event_at - event_at)) < 600
              AND EXTRACT(EPOCH FROM (next_event_at - event_at)) > 0
            GROUP BY screen
            ORDER BY visit_count DESC, screen
            LIMIT :limit
        """),
            {"hours": hours, "app_id": app_id, "limit": DWELL_SCREENS_SHOWN},
        )
        return list(result.all())

    async def get_exit_screens(
        self, db: AsyncSession, hours: int = 720, app_id: str | None = None
    ) -> list[tuple[str, int]]:
        """Screens users were on before backgrounding the app: the last one each session viewed, if
        within five minutes. One pass over each session: a `visit` is a screen view and all that
        follows it up to the next. (Joining every backgrounding to every earlier screen costs the
        square of a session's events, and a client chooses how many it sends.)"""
        result = await db.execute(
            text("""
            WITH walked AS (
                SELECT
                    app_id, session_id, name, "timestamp",
                    properties->>'screen' AS screen,
                    COUNT(*) FILTER (WHERE name = 'screen_viewed') OVER (
                        PARTITION BY app_id, session_id ORDER BY "timestamp", received_at, id
                    ) AS visit
                FROM events
                WHERE session_id IS NOT NULL
                  AND (name = 'app_entered_background'
                       OR (name = 'screen_viewed' AND properties->>'screen' IS NOT NULL))
                  AND (:hours <= 0 OR received_at >= NOW() - make_interval(hours => :hours))
                  AND (CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id)
            ),
            left_from AS (
                SELECT
                    name, "timestamp",
                    MAX(screen) FILTER (WHERE name = 'screen_viewed') OVER visited AS screen,
                    MAX("timestamp") FILTER (WHERE name = 'screen_viewed') OVER visited AS viewed_at
                FROM walked
                WINDOW visited AS (PARTITION BY app_id, session_id, visit)
            )
            SELECT screen, COUNT(*) AS exit_count
            FROM left_from
            WHERE name = 'app_entered_background'
              AND screen IS NOT NULL
              AND viewed_at > "timestamp" - INTERVAL '5 minutes'
            GROUP BY screen
            ORDER BY exit_count DESC, screen
            LIMIT 20
        """),
            {"hours": hours, "app_id": app_id},
        )
        return [(r.screen, r.exit_count) for r in result.all()]

    async def get_session_metrics(
        self, db: AsyncSession, hours: int = 720, app_id: str | None = None
    ) -> dict[str, Any]:
        """Aggregate session-level metrics: avg screens, avg duration, error rate."""
        result = await db.execute(
            text("""
            WITH session_stats AS (
                SELECT
                    session_id,
                    COUNT(*) FILTER (WHERE name = 'screen_viewed') AS screen_count,
                    COUNT(*) AS event_count,
                    COUNT(*) FILTER (WHERE name = 'error_occurred') AS error_count,
                    MAX("timestamp") - MIN("timestamp") AS duration
                FROM events
                WHERE session_id IS NOT NULL
                  AND (:hours <= 0 OR received_at >= NOW() - make_interval(hours => :hours))
                  AND (CAST(:app_id AS VARCHAR) IS NULL OR app_id = :app_id)
                GROUP BY session_id
            )
            SELECT
                COUNT(*) AS total_sessions,
                ROUND(AVG(screen_count)::numeric, 1) AS avg_screens,
                ROUND(AVG(event_count)::numeric, 1) AS avg_events,
                ROUND((AVG(EXTRACT(EPOCH FROM duration)) FILTER (WHERE measurable))::numeric, 0) AS avg_duration_seconds,
                ROUND((PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM duration)) FILTER (WHERE measurable))::numeric, 0) AS median_duration_seconds,
                SUM(error_count) AS total_errors,
                COUNT(*) FILTER (WHERE error_count > 0) AS sessions_with_errors
            FROM (
                SELECT *, duration <= make_interval(hours => :longest) AS measurable
                FROM session_stats
            ) AS sessions
            WHERE event_count > 1
        """),
            {"hours": hours, "app_id": app_id, "longest": LONGEST_SESSION_HOURS},
        )
        row = result.one()
        return {
            "total_sessions": row.total_sessions or 0,
            "avg_screens": float(row.avg_screens or 0),
            "avg_events": float(row.avg_events or 0),
            "avg_duration_seconds": int(row.avg_duration_seconds or 0),
            "median_duration_seconds": int(row.median_duration_seconds or 0),
            "total_errors": row.total_errors or 0,
            "sessions_with_errors": row.sessions_with_errors or 0,
        }

    async def get_properties_to_explore(
        self, db: AsyncSession, conditions: Conditions, limit: int = 500
    ) -> list[Row[str, dict[str, Any]]]:
        """(event name, properties) of the newest events whose properties are a JSON object with at
        least one key, for metadata analysis. An event stored without properties (JSON null, SQL
        NULL, `{}`) or with a list, string or number has no keys to analyse, and must not take a
        place in the newest-`limit` read from one that does. Each event gives at most
        EXPLORED_KEYS_PER_EVENT keys, none over EXPLORED_KEY_BYTES of UTF-8, its text values cut to
        EXPLORED_VALUE_LENGTH characters."""
        newest = (
            select(
                Event.id,
                Event.name,
                Event.properties,
                Event.received_at,
                Event.timestamp,
            )
            .where(
                and_(true(), *conditions),
                func.jsonb_typeof(Event.properties) == "object",
                Event.properties != {},
            )
            .order_by(*NEWEST_FIRST)
            .limit(limit)
            .subquery("newest")
        )
        entry = func.jsonb_each(newest.c.properties).table_valued(
            column("key", Text), column("value", JSONB), name="entry"
        )
        value = case(
            (
                func.jsonb_typeof(entry.c.value) == "string",
                func.to_jsonb(
                    func.left(
                        entry.c.value.op("#>>")(text("'{}'")), EXPLORED_VALUE_LENGTH
                    )
                ),
            ),
            else_=entry.c.value,
        ).label("value")
        read = (
            select(entry.c.key, value)
            .where(func.octet_length(entry.c.key) <= EXPLORED_KEY_BYTES)
            .limit(EXPLORED_KEYS_PER_EVENT)
            .lateral("explored")
        )
        query = (
            select(newest.c.name, func.jsonb_object_agg(read.c.key, read.c.value))
            .select_from(newest.join(read, true()))
            .group_by(
                newest.c.id, newest.c.name, newest.c.received_at, newest.c.timestamp
            )
            .order_by(
                newest.c.received_at.desc(),
                newest.c.timestamp.desc(),
                newest.c.id.desc(),
            )
        )
        return list((await db.execute(query)).all())

    async def property_key_summary(
        self, db: AsyncSession, key: str, conditions: Conditions
    ) -> Row[int, int, int]:
        """Over every event with a value for `key`: how many, distinct values, distinct names."""
        value = Event.properties[key].astext
        query = select(
            func.count(Event.id),
            func.count(func.distinct(value)),
            func.count(func.distinct(Event.name)),
        ).where(and_(true(), *conditions), _has_value(value))
        return (await db.execute(query)).one()

    async def property_values_by_name(
        self, db: AsyncSession, key: str, conditions: Conditions, limit: int
    ) -> list[Row[str, str, int]]:
        """(event name, value of `key`, count), commonest first; null and "" are no value."""
        value = Event.properties[key].astext
        query = (
            select(Event.name, value, func.count().label("cnt"))
            .where(and_(true(), *conditions), _has_value(value))
            .group_by(Event.name, value)
            .order_by(desc("cnt"))
            .limit(limit)
        )
        return list((await db.execute(query)).all())

    async def get_events_with_property_key(
        self, db: AsyncSession, key: str, conditions: Conditions, limit: int = 200
    ) -> list[Event]:
        """Get events that have a specific key in properties."""
        query = (
            select(Event)
            .where(and_(true(), *conditions), _has_value(Event.properties[key].astext))
            .order_by(*NEWEST_FIRST)
            .limit(limit)
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    @staticmethod
    def app_conditions(app_id: str | None) -> Conditions:
        """The app_id filter alone: no app means every app."""
        return [Event.app_id == app_id] if app_id else []

    @staticmethod
    def time_conditions(
        hours: int, app_id: str | None = None, event_name: str | None = None
    ) -> Conditions:
        """Build standard time + app_id filter conditions. hours=0 means all time."""
        conditions: Conditions = []
        if hours > 0:
            since = datetime.now(UTC) - timedelta(hours=hours)
            conditions.append(Event.received_at >= since)
        if app_id:
            conditions.append(Event.app_id == app_id)
        if event_name:
            conditions.append(Event.name == event_name)
        return conditions


event_crud = EventCRUD()
