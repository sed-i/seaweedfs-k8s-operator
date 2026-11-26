"""Utility helpers for the SeaweedFS charm."""

import http.client
import time

from core import S3_PORT


def create_bucket(
    bucket_name: str, host: str = "localhost", port: int = S3_PORT, timeout: float = 5.0
) -> http.client.HTTPResponse:
    """Create an S3 bucket via the SeaweedFS S3 API.

    Args:
        bucket_name: Name of the bucket to create.
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Seconds to wait for the endpoint to accept the connection and to answer.

    Returns:
        The HTTP response from the S3 endpoint.

    Raises:
        OSError: If the endpoint cannot be reached (`ConnectionError`, `TimeoutError`, ...).
    """
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    conn.request("PUT", f"/{bucket_name}")
    return conn.getresponse()


def wait_for_s3(
    host: str = "localhost", port: int = S3_PORT, timeout: float = 30.0, interval: float = 1.0
) -> None:
    """Block until the S3 endpoint answers an HTTP request, or the timeout elapses.

    Best effort: it does not report which of the two happened. A caller that goes on to use
    the endpoint finds out about an unreachable one from that call.

    Any HTTP response (including an error status) counts as "up"; only connection-level
    failures count as "down".

    Args:
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Maximum total time to wait, in seconds.
        interval: Pause between attempts, in seconds.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection(host, port, timeout=interval)
            try:
                conn.request("GET", "/")
                conn.getresponse().read()
            finally:
                conn.close()
            return
        except OSError:
            time.sleep(interval)
