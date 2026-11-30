# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Mimir and seaweedfs, deployed from the bundle in this folder, with the packed charm in place of
# the seaweedfs from Charmhub. What the charm made of the buckets is read back with its `shell`
# action, and mimir's own data in them shows that it was given them. The relation data itself is
# not looked at here: the unit tests cover it.
#
# The tests share one deployment, and go on from where the one before left it.

import pathlib
import re
import time
from collections.abc import Callable

import jubilant
import pytest
import yaml

HERE = pathlib.Path(__file__).parent
BUNDLE = HERE / "bundle.yaml"
CHARMCRAFT = yaml.safe_load((HERE.parents[1] / "charmcraft.yaml").read_text())

IMAGE = CHARMCRAFT["resources"]["seaweedfs-image"]["upstream-source"]
RELATION = "s3-credentials"
CONFIG_BUCKET = "config-bucket"
# Mimir writes it in the bucket that it was given, and only once it works against it.
MIMIR_DATA = "mimir_cluster_seed.json"


@pytest.fixture(scope="module")
def deployed(juju: jubilant.Juju, charm: pathlib.Path, tmp_path_factory: pytest.TempPathFactory):
    """Deploy the bundle, with the packed charm as swfs, and wait until everything is active."""
    bundle = yaml.safe_load(BUNDLE.read_text())
    swfs = bundle["applications"]["swfs"]
    # A local charm has neither a channel nor a revision, and gets its image from the bundle.
    swfs.pop("channel")
    swfs.pop("revision", None)
    swfs["charm"] = str(charm)
    swfs["resources"] = {"seaweedfs-image": IMAGE}

    path = tmp_path_factory.mktemp("bundle") / "bundle.yaml"
    path.write_text(yaml.safe_dump(bundle))
    juju.deploy(path, trust=True)  # the bundle asks for it: mimir needs the cloud credentials
    juju.wait(jubilant.all_active, error=jubilant.any_error)


def shell(juju: jubilant.Juju, command: str) -> str:
    """Run a `weed shell` command with the charm's action, and return what it printed."""
    return juju.run("swfs/0", "shell", {"command": command}).results["output"]


def bucket_names(juju: jubilant.Juju) -> list[str]:
    """Return the names of the buckets that seaweedfs has."""
    return [line.split()[0] for line in shell(juju, "s3.bucket.list").splitlines()]


def holds_mimir_data(juju: jubilant.Juju, bucket: str) -> bool:
    """Tell whether mimir has stored its data in the bucket."""
    return MIMIR_DATA in shell(juju, f"fs.tree /buckets/{bucket}")


def wait_until(condition: Callable[[], bool], what: str, timeout: float = 300):
    """Wait until the condition holds: it settles some time after the units are active."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Gave up waiting for {what}"
        time.sleep(3)


def bucket_asked_for_by_mimir(juju: jubilant.Juju) -> str:
    """Return the name of the bucket that mimir asks for: it is named after the relation id."""
    ids = [
        found.group(1)
        for name in bucket_names(juju)
        if (found := re.fullmatch(rf"{RELATION}-(\d+)", name))
    ]
    assert len(ids) == 1, f"Expected one bucket named after the relation, got {ids}"
    return f"relation-{ids[0]}"


@pytest.mark.usefixtures("deployed")
def test_mimir_stores_its_data_in_the_bucket_it_asks_for(juju: jubilant.Juju):
    asked_for = bucket_asked_for_by_mimir(juju)

    wait_until(lambda: holds_mimir_data(juju, asked_for), f"mimir to use {asked_for}")


@pytest.mark.usefixtures("deployed")
def test_the_bucket_named_after_the_relation_is_created_in_addition(juju: jubilant.Juju):
    assert bucket_asked_for_by_mimir(juju) in bucket_names(juju)


@pytest.mark.usefixtures("deployed")
def test_mimir_stores_its_data_in_the_bucket_of_the_config_option_once_it_is_set(
    juju: jubilant.Juju,
):
    asked_for = bucket_asked_for_by_mimir(juju)

    juju.config("swfs", {"bucket": CONFIG_BUCKET})

    wait_until(lambda: holds_mimir_data(juju, CONFIG_BUCKET), f"mimir to use {CONFIG_BUCKET}")
    assert {CONFIG_BUCKET, asked_for} <= set(bucket_names(juju))
    juju.wait(jubilant.all_active, error=jubilant.any_error)
