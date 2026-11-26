# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Tests of the network helpers (src/utils.py) against real local sockets.

import contextlib
import http.server
import socket
import threading
import time

import pytest

import utils


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("localhost", 0))
        return sock.getsockname()[1]


@contextlib.contextmanager
def s3_server(port: int, status: int = 200):
    """Serve every request with `status`, and record the requests as (method, path)."""
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            requests.append((self.command, self.path))
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_PUT = _answer  # noqa: N815 (`http.server` dispatches on these names)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("localhost", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield requests
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def silent_server(port: int, hang_up_after: float = 2.0):
    """Accept connections but never answer; hang up after `hang_up_after` seconds.

    The hang-up keeps a client that forgot its timeout from blocking the test run forever: it
    fails with a connection error instead.
    """
    with socket.socket() as sock:
        sock.bind(("localhost", port))
        sock.listen()

        def accept_then_hang_up():
            conn, _ = sock.accept()
            time.sleep(hang_up_after)
            conn.close()

        threading.Thread(target=accept_then_hang_up, daemon=True).start()
        yield


# --- create_bucket -------------------------------------------------------------------------


def test_create_bucket_puts_the_bucket_name():
    port = free_port()
    with s3_server(port) as requests:
        response = utils.create_bucket("my-bucket", port=port)

    assert response.status == 200
    assert requests == [("PUT", "/my-bucket")]


def test_create_bucket_returns_error_statuses_instead_of_raising():
    port = free_port()
    with s3_server(port, status=500):
        assert utils.create_bucket("b", port=port).status == 500


def test_create_bucket_raises_when_the_connection_is_refused():
    with pytest.raises(ConnectionRefusedError):
        utils.create_bucket("b", port=free_port())


def test_create_bucket_gives_up_on_an_endpoint_that_never_answers():
    port = free_port()
    started = time.monotonic()
    with silent_server(port), pytest.raises(TimeoutError):
        utils.create_bucket("b", port=port, timeout=0.2)

    assert time.monotonic() - started < 5


# --- wait_for_s3 ---------------------------------------------------------------------------


def test_wait_returns_at_once_when_the_endpoint_is_up():
    port = free_port()
    with s3_server(port):
        started = time.monotonic()
        utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert time.monotonic() - started < 2


def test_any_http_status_counts_as_up():
    port = free_port()
    with s3_server(port, status=403) as requests:
        utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert requests == [("GET", "/")]


def test_wait_sees_an_endpoint_that_comes_up_late():
    port = free_port()
    started = time.monotonic()

    def start_late():
        time.sleep(0.5)
        with s3_server(port):
            time.sleep(1)

    thread = threading.Thread(target=start_late, daemon=True)
    thread.start()
    utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert 0.4 < time.monotonic() - started < 5
    thread.join()


def test_wait_gives_up_after_the_timeout_without_raising():
    started = time.monotonic()

    utils.wait_for_s3(port=free_port(), timeout=0.5, interval=0.1)

    assert 0.4 < time.monotonic() - started < 5
