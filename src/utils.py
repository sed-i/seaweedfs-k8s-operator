"""Utility helpers for the SeaweedFS charm."""

import http.client
import time


def create_bucket(
    bucket_name: str, host: str = "localhost", port: int = 8333
) -> http.client.HTTPResponse:
    """Create an S3 bucket via the SeaweedFS S3 API.

    Args:
        bucket_name: Name of the bucket to create.
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.

    Returns:
        The HTTP response from the S3 endpoint.
    """
    conn = http.client.HTTPConnection(host, port)
    conn.request("PUT", f"/{bucket_name}")
    return conn.getresponse()


def wait_for_s3(
    host: str = "localhost", port: int = 8333, timeout: float = 30.0, interval: float = 1.0
) -> bool:
    """Block until the S3 endpoint answers an HTTP request, or the timeout elapses.

    Any HTTP response (including an error status) counts as "up"; only connection-level
    failures count as "down".

    Args:
        host: Hostname of the S3 endpoint.
        port: Port of the S3 endpoint.
        timeout: Maximum total time to wait, in seconds.
        interval: Pause between attempts, in seconds.

    Returns:
        True if the endpoint responded, False if the timeout elapsed first.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn = http.client.HTTPConnection(host, port, timeout=interval)
            try:
                conn.request("GET", "/")
                conn.getresponse().read()
            finally:
                conn.close()
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)
