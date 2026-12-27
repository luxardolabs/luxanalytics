"""Fetch this month's DB-IP City Lite file, the visitors' country and city (docs/web-analytics.md).

    python -m app.scripts.fetch_geoip /geoip/city.mmdb

Free under CC BY 4.0, published early each month: last month's is taken until this month's is out. The
file replaces the one in place only once it has been read whole. The app reads it when it starts, so
restart it afterwards.
"""

import gzip
import shutil
import sys
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from http.client import HTTPSConnection
from pathlib import Path

import maxminddb

from app.core.telemetry import create_client_span

HOST = "download.db-ip.com"
FILE = "/free/dbip-city-lite-{month}.mmdb.gz"
TIMEOUT_SECONDS = 60


def months(today: date) -> tuple[str, str]:
    """This month and the last, as the file names say them."""
    last = today.replace(day=1) - timedelta(days=1)
    return today.strftime("%Y-%m"), last.strftime("%Y-%m")


def fetch(month: str, target: Path) -> int:
    """Replace the file with that month's; the status the server answered."""
    part = target.with_suffix(".part")
    server = HTTPSConnection(HOST, timeout=TIMEOUT_SECONDS)
    try:
        with create_client_span("geoip", "download"):
            server.request("GET", FILE.format(month=month))
            answer = server.getresponse()
            if answer.status != HTTPStatus.OK:
                return answer.status
            with gzip.open(answer) as unpacked, part.open("wb") as file:
                shutil.copyfileobj(unpacked, file)
        with maxminddb.open_database(part, maxminddb.MODE_FILE) as reader:
            if "City" not in reader.metadata().database_type:
                raise ValueError("not a city file")
        part.chmod(0o644)
        part.replace(target)
        return answer.status
    finally:
        server.close()
        part.unlink(missing_ok=True)


def main(target: Path, today: date) -> int:
    for month in months(today):
        status = fetch(month, target)
        if status == HTTPStatus.OK:
            size = target.stat().st_size // 2**20
            sys.stdout.write(f"{month}: {target} ({size} MB)\n")
            return 0
        # Not published yet.
        sys.stderr.write(f"{month}: the server answered {status}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), datetime.now(UTC).date()))
