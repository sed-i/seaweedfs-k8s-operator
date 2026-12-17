# Copyright 2025 him
# See LICENSE file for licensing details.

import os
import pathlib

import jubilant
import pytest
import yaml

ROOT = pathlib.Path(__file__).parents[2]


@pytest.fixture(scope="module")
def juju(request: pytest.FixtureRequest):
    """Create a Juju model, on the current controller, for the tests of one module."""
    # Unit DEBUG logs, for `juju debug-log`, which a failure prints below.
    with jubilant.temp_model(config={"logging-config": "<root>=WARNING; unit=DEBUG"}) as juju:
        juju.wait_timeout = 20 * 60
        yield juju
        if request.session.testsfailed:
            print(juju.debug_log(limit=1000), end="")


@pytest.fixture(scope="session")
def charm() -> pathlib.Path:
    """Return the packed charm: `CHARM_PATH`, or else the one in the repo root."""
    if path := os.environ.get("CHARM_PATH"):
        return pathlib.Path(path).resolve()
    packed = list(ROOT.glob("*.charm"))
    if len(packed) != 1:
        pytest.fail(f"Pack the charm, or set CHARM_PATH: found {len(packed)} in {ROOT}")
    return packed[0]


@pytest.fixture(scope="session")
def image() -> str:
    """Return the workload image the charm is meant for: the upstream source of its resource."""
    charmcraft = yaml.safe_load((ROOT / "charmcraft.yaml").read_text())
    return charmcraft["resources"]["seaweedfs-image"]["upstream-source"]
