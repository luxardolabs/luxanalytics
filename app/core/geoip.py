"""Where a visitor is, from a local MaxMind-format city file (DB-IP City Lite, GEOIP_DB_PATH).

The address is looked up in the process and goes nowhere else. No file, or an address the file does
not hold, is no location: a visit is stored either way.
"""

import logging
from functools import cache
from typing import Any, NamedTuple

import maxminddb

from app.core.config import settings

logger = logging.getLogger(__name__)


class Location(NamedTuple):
    """An approximate place: ISO country code, then region and city in English."""

    country: str | None = None
    region: str | None = None
    city: str | None = None


NOWHERE = Location()


@cache
def _reader(path: str) -> maxminddb.Reader | None:
    """The open file, once per process: a new file is read from the next start."""
    try:
        # In memory, not mapped: a mapped file that is overwritten in place kills the process.
        return maxminddb.open_database(path, maxminddb.MODE_MEMORY)
    except (OSError, ValueError, maxminddb.InvalidDatabaseError) as e:
        logger.warning(
            "Location file unreadable: visits are stored without a location",
            extra={"error_type": type(e).__name__},
        )
        return None


def _english(place: object) -> str | None:
    names = place.get("names") if isinstance(place, dict) else None
    name = names.get("en") if isinstance(names, dict) else None
    return name if isinstance(name, str) and name else None


def locate(address: str) -> Location:
    """The address's location, NOWHERE when it is unknown."""
    reader = _reader(settings.GEOIP_DB_PATH) if settings.GEOIP_DB_PATH else None
    if reader is None:
        return NOWHERE
    try:
        found: Any = reader.get(address)
    except ValueError, maxminddb.InvalidDatabaseError:
        # Not an address (a proxy that forwarded none), or a damaged record.
        logger.debug("No location for this client address")
        return NOWHERE
    if not isinstance(found, dict):
        return NOWHERE
    country = found.get("country")
    code = country.get("iso_code") if isinstance(country, dict) else None
    regions = found.get("subdivisions")
    return Location(
        country=code if isinstance(code, str) and code else None,
        region=_english(regions[0]) if isinstance(regions, list) and regions else None,
        city=_english(found.get("city")),
    )
