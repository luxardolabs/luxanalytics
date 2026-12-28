# luxarch:logging-writer-contract asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit logging-writer-contract`.
"""What writes a line and which header values it never holds, asked of your copy of the logging module:
the part of its contract beside `luxarch --emit logging-contract`.

`luxarch --emit logging-contract --update <your contract>` writes this file beside it as
`test_logging_writer.py`, with the same module named on its one EDIT THIS line. A library puts a stream handler
on its own logger, at import or later, and that line would leave the process as bare text no redactor
saw. These tests pin that:

- a stream or file handler on a library's logger writes nothing: the record goes to the module's
  handler, through the redactor, `propagate` off or not;
- a handler that collects in memory still receives its records;
- a logger with no handler and `propagate` off stays off below a warning;
- a server's access log goes through the module, and one the server turned off stays off;
- a root logger something else has reconfigured dispatches as the standard library does;
- the value of `set-cookie`, `cookie`, `authorization`, `proxy-authorization` or `x-api-key` in a
  logged mapping or list of pairs is written as `[withheld]`, in both formats, nested too, while a
  plain string that holds such a word is written as passed.

Edit nothing else. A failure here is the module's contract broken, not a test to adapt.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

# --- EDIT THIS: where your copy of the emitted logging module is imported from. ---
LOGGING_MODULE = "app.core.logging_config"

# The stdlib methods the module replaces; named so the restore reads as what it is.
_REPLACED = ("makeRecord", "callHandlers")
_QUOTED = "quoted-from-the-caller"


@pytest.fixture(autouse=True)
def _restored() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    stock = {name: getattr(logging.Logger, name) for name in _REPLACED}
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, method in stock.items():
            setattr(logging.Logger, name, method)


@pytest.fixture(autouse=True)
def _json_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")


def _configure(**options: Any) -> None:
    module = importlib.import_module(LOGGING_MODULE)
    module.configure_logging(service="contract", version="1", **options)


def _scrub(part: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v.replace(_QUOTED, "[gone]") if isinstance(v, str) else v
        for k, v in part.items()
    }


def _library(
    monkeypatch: pytest.MonkeyPatch, name: str, handler: logging.Handler
) -> logging.Logger:
    """A library's logger with a handler of its own and `propagate` off, undone after the test."""
    log = logging.getLogger(f"luxarch.logging_writer_contract.{name}")
    monkeypatch.setattr(log, "handlers", [handler])
    monkeypatch.setattr(log, "propagate", False)
    return log


@pytest.mark.parametrize("kind", ["stream", "file"])
def test_a_librarys_own_handler_writes_nothing_and_the_module_writes_the_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    kind: str,
) -> None:
    path = tmp_path / "library.log"
    with path.open("w", encoding="utf-8") as stream:
        own: logging.Handler = (
            logging.StreamHandler(stream)
            if kind == "stream"
            else logging.FileHandler(tmp_path / "library.log", delay=True)
        )
        _configure(redact=_scrub)
        _library(monkeypatch, kind, own).warning("token %s", _QUOTED)
        own.close()
    assert path.read_text(encoding="utf-8") == ""
    (line,) = capsys.readouterr().out.splitlines()
    assert _QUOTED not in line and json.loads(line)["message"].startswith("token ")


def test_a_handler_that_collects_in_memory_still_receives_its_records(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = io.StringIO()
    own = logging.StreamHandler(kept)
    own.setLevel(logging.WARNING)
    _configure()
    log = _library(monkeypatch, "memory", own)
    log.setLevel(logging.DEBUG)
    log.info("below the handler's level")
    log.warning("captured")
    assert kept.getvalue() == "captured\n"
    assert capsys.readouterr().out == ""


def test_a_logger_turned_off_stays_off_but_for_a_warning_the_module_writes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure()
    log = _library(monkeypatch, "off", logging.NullHandler())
    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.info("off")
    log.warning("seen")
    (line,) = capsys.readouterr().out.splitlines()
    assert json.loads(line)["message"] == "seen"


def test_a_root_logger_reconfigured_since_dispatches_as_the_standard_library_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure()
    path = tmp_path / "library.log"
    with path.open("w", encoding="utf-8") as stream:
        logging.getLogger().handlers[:] = []
        _library(monkeypatch, "stock", logging.StreamHandler(stream)).warning("own")
    assert path.read_text(encoding="utf-8") == "own\n"


@pytest.mark.parametrize("name", ["uvicorn.access", "gunicorn.access"])
def test_an_access_log_goes_through_the_module_unless_the_server_turned_it_off(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    server = logging.getLogger(name)
    monkeypatch.setattr(server, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(server, "propagate", False)
    _configure()
    assert server.handlers == [] and server.propagate is True
    server.propagate = False  # no handler and no propagation: `--no-access-log`
    _configure()
    assert server.handlers == [] and server.propagate is False


# ── header values ──

_SECRETS = ("Set-Cookie", "COOKIE", "authorization", "Proxy-Authorization", "X-Api-Key")


class _Unreadable(dict[str, str]):
    """A headers object that raises when it is read."""

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError(_QUOTED)

    def items(self) -> Any:
        raise RuntimeError(_QUOTED)


def _deep(value: object) -> object:
    for _ in range(40):
        value = [value]
    return value


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_a_secret_header_keeps_its_name_and_never_its_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    monkeypatch.setenv("LOG_FORMAT", fmt)
    _configure()
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    headers = dict.fromkeys(_SECRETS, _QUOTED) | {"Accept": "kept/kept"}
    wire = [(name.encode(), _QUOTED.encode()) for name in _SECRETS]
    log.warning("as the one argument %s", headers)
    log.warning("among arguments %s %s", "first", headers)
    log.warning("wire %s", wire)
    log.warning("a view %s", headers.items())
    log.warning("nested %s", ({"scope": {"headers": tuple(wire)}}, 1))
    log.warning(headers)
    log.warning("extra", extra={"sent": [headers], "Authorization": _QUOTED})
    cyclic: list[Any] = [headers]
    cyclic.append(cyclic)
    log.warning("cyclic %s", cyclic)
    out = capsys.readouterr().out
    assert _QUOTED not in out and len(out.splitlines()) == 8
    for name in _SECRETS:
        assert name in out
    assert out.count("kept/kept") == 6 and "[withheld]" in out


@pytest.mark.parametrize("value", ["unreadable", "deep", "wide"])
def test_what_cannot_be_looked_through_is_withheld(
    capsys: pytest.CaptureFixture[str], value: str
) -> None:
    _configure()
    secret = {"cookie": _QUOTED}
    logged: object = {
        "unreadable": _Unreadable(cookie=_QUOTED),
        "deep": _deep(secret),
        "wide": [secret, [{"n": n} for n in range(30_000)]],
    }[value]
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    log.warning("got %s %s", logged, 1)
    out = capsys.readouterr().out
    assert _QUOTED not in out and "withheld" in out


def test_a_plain_string_or_a_lone_pair_is_written_as_passed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _configure()
    log = logging.getLogger("luxarch.logging_writer_contract.headers")
    log.warning("%s: %s %s", "authorization", "cookie", ("x-api-key", "required"))
    log.warning("rows %s", [("a", 1), {"cookies": 2}])
    out = capsys.readouterr().out
    assert "withheld" not in out and "required" in out
