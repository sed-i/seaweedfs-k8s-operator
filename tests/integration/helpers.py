# Copyright 2025 him
# See LICENSE file for licensing details.

"""What the integration tests of the charm have in common."""

import time
from collections.abc import Callable

import jubilant


def shell(juju: jubilant.Juju, command: str) -> str:
    """Run a `weed shell` command with the charm's action, and return what it printed."""
    return juju.run("swfs/0", "shell", {"command": command}).results["output"]


def bucket_names(juju: jubilant.Juju) -> list[str]:
    """Return the names of the buckets that seaweedfs has."""
    return [line.split()[0] for line in shell(juju, "s3.bucket.list").splitlines()]


def wait_until(condition: Callable[[], bool], what: str, timeout: float = 300):
    """Wait until the condition holds: it settles some time after the units are active."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Gave up waiting for {what}"
        time.sleep(3)
