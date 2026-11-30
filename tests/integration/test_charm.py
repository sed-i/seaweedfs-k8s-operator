# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Mimir and seaweedfs, deployed from the bundle in this folder, with the packed charm in place of
# the seaweedfs from Charmhub. What the charm made of the buckets is read back with its `shell`
# action.

import json
import pathlib

import jubilant
import pytest
import yaml

HERE = pathlib.Path(__file__).parent
BUNDLE = HERE / "bundle.yaml"
CHARMCRAFT = yaml.safe_load((HERE.parents[1] / "charmcraft.yaml").read_text())

CONFIG_BUCKET = CHARMCRAFT["config"]["options"]["bucket"]["default"]
IMAGE = CHARMCRAFT["resources"]["seaweedfs-image"]["upstream-source"]
RELATION = "s3-credentials"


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


def bucket_names(juju: jubilant.Juju) -> list[str]:
    """Return the names of the buckets that seaweedfs has, as `weed shell` lists them."""
    task = juju.run("swfs/0", "shell", {"command": "s3.bucket.list"})
    return [line.split()[0] for line in task.results["output"].splitlines()]


def mimir_relation_id(juju: jubilant.Juju) -> int:
    """Return the id of the relation between swfs and the mimir coordinator."""
    shown = json.loads(juju.cli("show-unit", "swfs/0", "--format", "json"))
    relations = [
        relation
        for relation in shown["swfs/0"]["relation-info"]
        if relation["endpoint"] == RELATION and "mc/0" in relation["related-units"]
    ]
    assert len(relations) == 1
    return relations[0]["relation-id"]


@pytest.mark.usefixtures("deployed")
def test_the_bucket_of_the_config_option_is_created(juju: jubilant.Juju):
    assert CONFIG_BUCKET in bucket_names(juju)


@pytest.mark.usefixtures("deployed")
def test_mimir_gets_a_bucket_of_its_own(juju: jubilant.Juju):
    assert f"{RELATION}-{mimir_relation_id(juju)}" in bucket_names(juju)
