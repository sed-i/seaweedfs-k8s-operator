# Copyright 2025 him
# See LICENSE file for licensing details.

"""What the integration tests of the charm have in common."""

import datetime
import hashlib
import hmac
import time
import urllib.error
import urllib.request
from collections.abc import Callable

import jubilant

S3_PORT = 8333
REGION = "us-east-1"

Credentials = tuple[str, str]  # access key, secret key


def shell(juju: jubilant.Juju, command: str, unit: str = "swfs/0") -> str:
    """Run a `weed shell` command with the charm's action, and return what it printed."""
    return juju.run(unit, "shell", {"command": command}).results["output"]


def bucket_names(juju: jubilant.Juju) -> list[str]:
    """Return the names of the buckets that seaweedfs has."""
    return [line.split()[0] for line in shell(juju, "s3.bucket.list").splitlines()]


def wait_until(condition: Callable[[], bool], what: str, timeout: float = 300):
    """Wait until the condition holds: it settles some time after the units are active."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Gave up waiting for {what}"
        time.sleep(3)


def signature_headers(
    method: str, host: str, path: str, body: bytes, credentials: Credentials
) -> dict[str, str]:
    """Return the headers that sign a request with AWS Signature Version 4."""
    access_key, secret_key = credentials
    now = datetime.datetime.now(datetime.UTC)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = hashlib.sha256(body).hexdigest()
    signed = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": stamp}
    names = ";".join(sorted(signed))
    headers = "".join(f"{name}:{value}\n" for name, value in sorted(signed.items()))
    request = "\n".join([method, path, "", headers, names, payload])  # no query string
    scope = f"{day}/{REGION}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(request.encode()).hexdigest()]
    )
    key = f"AWS4{secret_key}".encode()
    for part in (day, REGION, "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "x-amz-content-sha256": payload,
        "x-amz-date": stamp,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={names}, Signature={signature}"
        ),
    }


def s3(
    address: str, method: str, path: str, body: bytes = b"", credentials: Credentials | None = None
) -> tuple[int, str]:
    """Send a request to the S3 endpoint, signed if there are credentials; return what came."""
    host = f"{address}:{S3_PORT}"
    headers = signature_headers(method, host, path, body, credentials) if credentials else {}
    request = urllib.request.Request(
        f"http://{host}{path}", data=body or None, method=method, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
