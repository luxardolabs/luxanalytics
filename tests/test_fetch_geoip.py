"""The monthly location file (app/scripts/fetch_geoip.py): which month, and what a bad download leaves."""

import gzip
import io
from collections.abc import Callable
from datetime import date
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Self

import maxminddb
import pytest

from app.scripts import fetch_geoip

TODAY = date(2027, 1, 2)
NEW = b"the new file"


class _Answer(io.BytesIO):
    def __init__(self, status: int, content: bytes = b"") -> None:
        super().__init__(content)
        self.status = status


class _Reader:
    """Reads the first bytes as the kind of file it is."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        return None

    def metadata(self) -> SimpleNamespace:
        kind = "ASN" if self.path.read_bytes() == b"asn" else "DBIP-City-Lite"
        return SimpleNamespace(database_type=kind)


@pytest.fixture
def publish(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, bytes]], None]:
    """What DB-IP has: {month: the bytes it answers}; 404 for any other."""
    monkeypatch.setattr(maxminddb, "open_database", lambda path, mode: _Reader(path))

    def published(files: dict[str, bytes]) -> None:
        class Server:
            def __init__(self, host: str, timeout: float) -> None:
                self.answer = _Answer(404)

            def request(self, method: str, path: str) -> None:
                for month, content in files.items():
                    if month in path:
                        self.answer = _Answer(200, content)

            def getresponse(self) -> _Answer:
                return self.answer

            def close(self) -> None:
                self.answer.close()

        monkeypatch.setattr(fetch_geoip, "HTTPSConnection", Server)

    return published


@pytest.mark.parametrize(
    ("months", "code", "kept"),
    [
        (["2027-01", "2026-12"], 0, b"2027-01"),
        (["2026-12"], 0, b"2026-12"),
        ([], 1, b"old"),
    ],
    ids=["this-month", "last-month", "neither"],
)
def test_the_newest_published_month_is_taken(
    publish: Callable[[dict[str, bytes]], None],
    tmp_path: Path,
    months: list[str],
    code: int,
    kept: bytes,
) -> None:
    target = tmp_path / "city.mmdb"
    target.write_bytes(b"old")
    publish({month: gzip.compress(month.encode()) for month in months})
    assert (fetch_geoip.main(target, TODAY), target.read_bytes()) == (code, kept)
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(
    "answer",
    [b"<html>", gzip.compress(NEW)[:-9], gzip.compress(b"asn")],
    ids=["not-gzip", "cut-short", "another-kind"],
)
def test_a_bad_download_leaves_the_file_in_place(
    publish: Callable[[dict[str, bytes]], None], tmp_path: Path, answer: bytes
) -> None:
    target = tmp_path / "city.mmdb"
    target.write_bytes(b"old")
    publish({"2027-01": answer})
    with pytest.raises((OSError, EOFError, ValueError)):
        fetch_geoip.main(target, TODAY)
    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]
