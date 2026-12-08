# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Fixtures of the scenarios of the imperative shell (src/charm.py).
#
# The steps call `ops.testing` directly. The `state` fixture is the `testing.State` of the
# scenario: Given steps replace it by a changed copy, When steps by the output of a run, and Then
# steps read it.
#
# Only the network and the clock are faked (`create_bucket`, `wait_for_s3`, `probe_s3`, `sleep`);
# Juju and Pebble are simulated by `ops.testing`.

from collections.abc import Iterator
from unittest.mock import Mock, patch

import ops.testing as testing
import pytest
from support import OK, WEED_SHELL, WEED_VERSION, WEED_VERSION_STDOUT, pod_fqdn

from charm import SeaweedfsK8S


@pytest.fixture
def ctx():
    return testing.Context(SeaweedfsK8S)


@pytest.fixture(autouse=True)
def fqdn():
    """Put the unit on pod 0; never look up the host name."""
    with patch("charm.socket.getfqdn", return_value=pod_fqdn(0)) as mock:
        yield mock


@pytest.fixture
def state(tmp_path):
    """Start from the leader of one unit, with a reachable workload container and its storage."""
    data = tmp_path / "data"
    data.mkdir()
    seaweedfs = testing.Container(
        "seaweedfs",
        can_connect=True,
        mounts={"data": testing.Mount(location="/data", source=data)},
        execs={
            testing.Exec(WEED_VERSION, stdout=WEED_VERSION_STDOUT),
            testing.Exec(WEED_SHELL),
        },
    )
    storage = testing.Storage("data", index=0)
    return testing.State(leader=True, containers=[seaweedfs], storages=[storage])


@pytest.fixture
def hook_inputs() -> list[testing.State]:
    """Collect the states that the hooks of the scenario ran on, oldest first."""
    return []


@pytest.fixture
def action_failures() -> Iterator[list[testing.ActionFailed]]:
    """Collect the action failures that no step has expected, and turn them into an error."""
    failures: list[testing.ActionFailed] = []
    yield failures
    assert not failures, f"The action failed: {failures[0]}"


@pytest.fixture
def hook_failures() -> Iterator[list[testing.errors.UncaughtCharmError]]:
    """Collect the hook failures that no step has expected, and turn them into an error."""
    failures: list[testing.errors.UncaughtCharmError] = []
    yield failures
    assert not failures, f"The hook failed: {failures[0]}"


@pytest.fixture(autouse=True)
def create_bucket():
    """Accept every bucket at the S3 endpoint; never reach the network."""
    with patch("charm.create_bucket", return_value=OK) as mock:
        yield mock


@pytest.fixture(autouse=True)
def wait_for_s3():
    """Report the S3 endpoint as up by the time the workload has been replanned."""
    with patch("charm.wait_for_s3", return_value=OK) as mock:
        yield mock


@pytest.fixture(autouse=True)
def probe_s3():
    """Report the S3 endpoint as up; never touch the network."""
    with patch("charm.probe_s3", return_value=OK) as mock:
        yield mock


@pytest.fixture(autouse=True)
def sleep():
    """Do not really wait between bucket creation retries."""
    with patch("charm.sleep") as mock:
        yield mock


@pytest.fixture(autouse=True)
def network(create_bucket, wait_for_s3, probe_s3):
    """Record the calls of the network fakes in order, in the `mock_calls` of this mock."""
    network = Mock()
    network.attach_mock(wait_for_s3, "wait_for_s3")
    network.attach_mock(probe_s3, "probe_s3")
    network.attach_mock(create_bucket, "create_bucket")
    return network
