"""Fetch this month's DB-IP City Lite file, the visitors' country and city (docs/web-analytics.md).

    python -m app.scripts.fetch_geoip /geoip/city.mmdb

Free under CC BY 4.0, published early each month: last month's is taken until this month's is out. The
file replaces the one in place only once it has been read whole. The app reads it when it starts, so
restart it afterwards.
"""

import gzip
import shutil
import sys
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import maxminddb

SOURCE = "https://download.db-ip.com/free/dbip-city-lite-{month}.mmdb.gz"
TIMEOUT_SECONDS = 60


def months(today: date) -> tuple[str, str]:
    """This month and the last, as the file names say them."""
    last = today.replace(day=1) - timedelta(days=1)
    return today.strftime("%Y-%m"), last.strftime("%Y-%m")


def fetch(url: str, target: Path) -> None:
    part = target.with_suffix(".part")
    try:
        with (
            urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as answer,
            gzip.open(answer) as unpacked,
            part.open("wb") as file,
        ):
            shutil.copyfileobj(unpacked, file)
        with maxminddb.open_database(part, maxminddb.MODE_FILE) as reader:
            if "City" not in reader.metadata().database_type:
                raise ValueError("not a city file")
        part.chmod(0o644)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)


def main(target: Path, today: date) -> int:
    for month in months(today):
        try:
            fetch(SOURCE.format(month=month), target)
        except urllib.error.HTTPError as e:
            # Not published yet.
            sys.stderr.write(f"{month}: the server answered {e.code}\n")
            continue
        sys.stdout.write(f"{month}: {target} ({target.stat().st_size // 2**20} MB)\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), datetime.now(UTC).date()))
