# Copyright 2025 him
# See LICENSE file for licensing details.
#
# The seaweedfs charm on its own, without mimir: what its S3 endpoint lets through, and that every
# bucket can be written to. The requests go from here to the address of the unit, so it has to be
# reachable from where the tests run, as it is with a local Kubernetes. What the workload keeps in
# volumes is read back with the `shell` action of the charm.
#
# The tests share one deployment, and go on from where the one before left it.

import datetime
import hashlib
import hmac
import re
import urllib.error
import urllib.request

import jubilant
import pytest
from helpers import bucket_names, shell, wait_until

APP = "swfs"
S3_PORT = 8333
REGION = "us-east-1"
CONFIG_BUCKET = "config-bucket"

Credentials = tuple[str, str]  # access key, secret key


@pytest.fixture(scope="module")
def deployed(juju: jubilant.Juju, charm, image: str):
    """Deploy the charm alone, with its default 1 GiB of storage, and wait until it is active."""
    juju.deploy(charm, APP, resources={"seaweedfs-image": image})
    juju.wait(jubilant.all_active, error=jubilant.any_error)


@pytest.fixture(scope="module")
def address(juju: jubilant.Juju, deployed) -> str:
    """Return the address of the unit."""
    return juju.status().apps[APP].units[f"{APP}/0"].address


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


def volumes_in_use(juju: jubilant.Juju) -> int:
    """Return how many volumes the workload keeps, of all the buckets and of its own."""
    found = re.search(r"hdd\(volume:(\d+)/\d+", shell(juju, "volume.list"))
    assert found, "No volume count in what `volume.list` printed"
    return int(found.group(1))


def volumes_of(juju: jubilant.Juju, bucket: str) -> int:
    """Return how many volumes the bucket has: each bucket is a collection of volumes."""
    return re.findall(r"Collection:([^,]*),", shell(juju, "volume.list")).count(bucket)


def test_a_request_without_credentials_is_let_through(address: str):
    assert s3(address, "PUT", "/anonymous-bucket")[0] == 200
    assert s3(address, "PUT", "/anonymous-bucket/seed.json", b"{}")[0] == 200
    assert s3(address, "GET", "/anonymous-bucket/seed.json") == (200, "{}")
    status, listing = s3(address, "GET", "/")
    assert status == 200 and "anonymous-bucket" in listing
    assert s3(address, "DELETE", "/anonymous-bucket/seed.json")[0] == 204
    assert s3(address, "DELETE", "/anonymous-bucket")[0] == 204


@pytest.mark.parametrize(
    "credentials, error",
    [
        (("nobody", "nothing"), "InvalidAccessKeyId"),
        (("placeholder", "nothing"), "SignatureDoesNotMatch"),
    ],
)
def test_a_request_with_wrong_credentials_is_refused(
    address: str, credentials: Credentials, error: str
):
    status, body = s3(address, "GET", "/", credentials=credentials)

    assert status == 403
    assert error in body


@pytest.mark.parametrize("credentials", [("placeholder", "placeholder"), ("admin", "admin")])
def test_a_request_with_the_credentials_of_the_charm_is_accepted(
    address: str, credentials: Credentials
):
    assert s3(address, "GET", "/", credentials=credentials)[0] == 200


def test_every_bucket_can_be_written_to(address: str):
    # Each bucket needs a volume of its own. With weed 4 and `-volume.max=0`, the 1 GiB of storage
    # was room for one volume only: the second bucket got "We encountered an internal error".
    for bucket in ("first-bucket", "second-bucket", "third-bucket"):
        assert s3(address, "PUT", f"/{bucket}")[0] == 200
        assert s3(address, "PUT", f"/{bucket}/seed.json", b"{}")[0] == 200


def test_a_volume_is_added_when_the_bucket_of_the_config_option_is_first_written_to(
    juju: jubilant.Juju, address: str
):
    before = volumes_in_use(juju)

    juju.config(APP, {"bucket": CONFIG_BUCKET})
    wait_until(lambda: CONFIG_BUCKET in bucket_names(juju), f"{CONFIG_BUCKET} to be created")
    assert volumes_of(juju, CONFIG_BUCKET) == 0  # a bucket takes a volume with its first data
    assert s3(address, "PUT", f"/{CONFIG_BUCKET}/seed.json", b"{}")[0] == 200

    wait_until(lambda: volumes_of(juju, CONFIG_BUCKET) > 0, f"a volume for {CONFIG_BUCKET}")
    assert volumes_in_use(juju) > before
