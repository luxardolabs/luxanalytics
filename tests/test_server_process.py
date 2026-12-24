"""`python -m app.server_main` as a process of its own: a stop while it waits for the database, a
WebSocket handshake, and the client address behind a proxy."""

import base64
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
STOP_GRACE_SECONDS = 10.0

# The image's start, on a port of its own.
_SERVE = """
import runpy, sys
import uvicorn
config = uvicorn.Config
uvicorn.Config = lambda *a, **options: config(*a, **{**options, "port": int(sys.argv[1])})
runpy.run_module("app.server_main", run_name="__main__", alter_sys=True)
"""


class Server:
    def __init__(self, env: dict[str, str]) -> None:
        with socket.socket() as s:
            s.bind(("0.0.0.0", 0))
            self.port = int(s.getsockname()[1])
        self.lines: list[str] = []
        self.process = subprocess.Popen(
            [sys.executable, "-c", _SERVE, str(self.port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=ROOT,
            env={**os.environ, "OTEL_TRACES_EXPORTER": "none", **env},
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.append(line)

    @property
    def log(self) -> str:
        return "".join(self.lines)

    def wait_for(self, needle: str) -> None:
        deadline = time.monotonic() + 90
        while needle not in self.log:
            assert self.process.poll() is None, self.log[-3000:]
            assert time.monotonic() < deadline, self.log[-3000:]
            time.sleep(0.1)

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(20)
        self._reader.join(20)
        assert self.process.stdout is not None
        self.process.stdout.close()


@contextmanager
def _server(env: dict[str, str], ready: str) -> Iterator[Server]:
    server = Server(env)
    try:
        server.wait_for(ready)
        yield server
    finally:
        server.close()


UP = "Application startup completed"


@pytest.fixture
def database(real_commits: None) -> dict[str, str]:
    """This worker's own database, which the process opens its own connections to."""
    return {"DATABASE_URL": os.environ["DATABASE_URL"]}


@pytest.mark.db
def test_a_stop_while_waiting_for_the_database_ends_the_start(
    database: dict[str, str],
) -> None:
    absent = make_url(database["DATABASE_URL"]).set(host="127.0.0.1", port=1)
    env = {"DATABASE_URL": absent.render_as_string(hide_password=False)}
    with _server(env, "database not ready") as server:
        started = time.monotonic()
        server.process.send_signal(signal.SIGTERM)
        code = server.process.wait(60)
        seconds = time.monotonic() - started

    assert seconds < STOP_GRACE_SECONDS
    assert code == 128 + signal.SIGTERM


@pytest.mark.db
def test_a_websocket_handshake_is_an_ordinary_request(database: dict[str, str]) -> None:
    """Handed over as a WebSocket it passes no request limit, and its query string is logged."""
    with _server(database, UP) as server:
        with socket.create_connection(("127.0.0.1", server.port), 10) as conn:
            conn.sendall(
                b"GET /dashboard/events?user_id=websocket-person HTTP/1.1\r\n"
                b"Host: localhost\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                b"Sec-WebSocket-Key: " + base64.b64encode(bytes(16)) + b"\r\n"
                b"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            answer = conn.recv(4000).decode().lower()
        time.sleep(1)
        log = server.log

    assert answer.startswith("http/1.1 303")
    assert "x-ratelimit-limit" in answer
    assert "websocket-person" not in log


@pytest.mark.db
def test_uvicorn_never_picks_the_client_address(database: dict[str, str]) -> None:
    """FORWARDED_ALLOW_IPS is uvicorn's own variable: with it, the leftmost X-Forwarded-For entry,
    which the client writes, would replace the peer that TRUSTED_PROXIES is checked against."""
    own = socket.gethostbyname(socket.gethostname())
    env = {
        **database,
        "TRUSTED_PROXIES": f"127.0.0.1,::1,{own}",
        "FORWARDED_ALLOW_IPS": "*",
    }
    real = f"2001:db8:{uuid4().hex[:4]}:{uuid4().hex[:4]}::1"
    with _server(env, UP) as server:
        codes = [
            httpx.post(
                f"http://{own}:{server.port}/login",
                data={"username": "admin", "password": "wrong"},
                headers={
                    "Host": "localhost",
                    "X-Forwarded-For": f"203.0.113.{n}, {real}",
                },
                timeout=30,
            ).status_code
            for n in range(7)
        ]

    assert codes == [303] * 5 + [429] * 2
