# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Tests of the network helpers (src/utils.py) against real local sockets.

import contextlib
import http.server
import socket
import threading
import time

import core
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

        def log_message(self, format, *args):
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


@contextlib.contextmanager
def garbage_server(port: int):
    """Accept one connection and answer with something that is not HTTP."""
    with socket.socket() as sock:
        sock.bind(("localhost", port))
        sock.listen()

        def accept_then_babble():
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"this is not http\r\n\r\n")

        threading.Thread(target=accept_then_babble, daemon=True).start()
        yield


# --- create_bucket -------------------------------------------------------------------------


def test_create_bucket_puts_the_bucket_name():
    port = free_port()
    with s3_server(port) as requests:
        response = utils.create_bucket("my-bucket", port=port)

    assert response == core.HttpReply(200)
    assert requests == [("PUT", "/my-bucket")]


def test_create_bucket_escapes_the_bucket_name():
    # A name that is not a URL path must not make the request fail with an exception.
    port = free_port()
    with s3_server(port) as requests:
        response = utils.create_bucket("my bucket/x", port=port)

    assert response == core.HttpReply(200)
    assert requests == [("PUT", "/my%20bucket%2Fx")]


def test_create_bucket_returns_error_statuses():
    port = free_port()
    with s3_server(port, status=500):
        assert utils.create_bucket("b", port=port) == core.HttpReply(500)


def test_create_bucket_reports_a_refused_connection():
    response = utils.create_bucket("b", port=free_port())

    assert isinstance(response, core.NoReply)
    assert "refused" in response.reason.lower()


def test_create_bucket_reports_an_endpoint_that_never_answers():
    port = free_port()
    started = time.monotonic()
    with silent_server(port):
        response = utils.create_bucket("b", port=port, timeout=0.2)

    assert isinstance(response, core.NoReply)
    assert time.monotonic() - started < 5


def test_create_bucket_reports_an_endpoint_that_speaks_no_http():
    port = free_port()
    with garbage_server(port):
        response = utils.create_bucket("b", port=port)

    assert isinstance(response, core.NoReply)


# --- probe_s3 ------------------------------------------------------------------------------


def test_probe_asks_the_endpoint_once():
    port = free_port()
    with s3_server(port, status=500) as requests:
        assert utils.probe_s3(port=port) == core.HttpReply(500)
    assert requests == [("GET", "/")]


def test_probe_reports_a_refused_connection():
    response = utils.probe_s3(port=free_port())

    assert isinstance(response, core.NoReply)


# --- wait_for_s3 ---------------------------------------------------------------------------


def test_wait_returns_at_once_when_the_endpoint_is_up():
    port = free_port()
    with s3_server(port):
        started = time.monotonic()
        response = utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert response == core.HttpReply(200)
    assert time.monotonic() - started < 2


def test_any_http_status_counts_as_up():
    port = free_port()
    with s3_server(port, status=403) as requests:
        response = utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert response == core.HttpReply(403)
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
    response = utils.wait_for_s3(port=port, timeout=10, interval=0.1)

    assert response == core.HttpReply(200)
    assert 0.4 < time.monotonic() - started < 5
    thread.join()


def test_wait_gives_up_after_the_timeout_and_says_why():
    started = time.monotonic()

    response = utils.wait_for_s3(port=free_port(), timeout=0.5, interval=0.1)

    assert isinstance(response, core.NoReply)
    assert 0.4 < time.monotonic() - started < 5


def test_wait_tries_once_even_with_no_time_to_wait():
    port = free_port()
    with s3_server(port) as requests:
        response = utils.wait_for_s3(port=port, timeout=0)

    assert response == core.HttpReply(200)
    assert requests == [("GET", "/")]
