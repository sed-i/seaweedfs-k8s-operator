"""Utility helpers for the SeaweedFS charm."""

import http.client
import time
import urllib.parse

import core


def create_bucket(
    bucket_name: str,
    host: str = "localhost",
    port: int = core.S3_PORT,
    timeout: float = 5.0,
) -> core.S3Response:
    """Create an S3 bucket via the SeaweedFS S3 API.

    Args:
        bucket_name: Name of the bucket to create.
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Seconds to wait for the endpoint to accept the connection and to answer.

    Returns:
        The HTTP status the endpoint answered with, or why there was no answer. Never raises
        for a network or protocol error.
    """
    path = f"/{urllib.parse.quote(bucket_name, safe='')}"
    return _send("PUT", path, host, port, timeout)


def probe_s3(
    host: str = "localhost",
    port: int = core.S3_PORT,
    timeout: float = 5.0,
) -> core.S3Response:
    """Ask the S3 endpoint once whether it is up.

    Any HTTP response (including an error status) counts as "up"; only connection-level
    failures count as "down".

    Args:
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Seconds to wait for the endpoint to accept the connection and to answer.

    Returns:
        The HTTP status the endpoint answered with, or why there was no answer. Never raises
        for a network or protocol error.
    """
    return _send("GET", "/", host, port, timeout)


def wait_for_s3(
    host: str = "localhost",
    port: int = core.S3_PORT,
    timeout: float = 30.0,
    interval: float = 1.0,
) -> core.S3Response:
    """Block until the S3 endpoint answers an HTTP request, or the timeout elapses.

    Any HTTP response (including an error status) counts as "up"; only connection-level
    failures count as "down". The endpoint is tried at least once.

    Args:
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Maximum total time to wait, in seconds.
        interval: Pause between attempts, in seconds.

    Returns:
        The first answer, or the last failure if the endpoint never answered.
    """
    deadline = time.monotonic() + timeout
    while True:
        response = _send("GET", "/", host, port, timeout=interval)
        remaining = deadline - time.monotonic()
        if isinstance(response, core.HttpReply) or remaining <= 0:
            return response
        time.sleep(min(interval, remaining))


def _send(method: str, path: str, host: str, port: int, timeout: float) -> core.S3Response:
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        response.read()
        return core.HttpReply(response.status)
    except (OSError, http.client.HTTPException) as e:
        return core.NoReply(str(e) or type(e).__name__)
    finally:
        conn.close()
