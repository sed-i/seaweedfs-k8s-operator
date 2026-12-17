# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Scaling the charm: every unit joins the cluster on its own, new data gets as many copies as the
# `copies` option says, and what a unit that is removed held is still there afterwards. The
# requests go from here to the address of unit 0, which has the S3 endpoint the related charms get,
# so it has to be reachable from where the tests run, as it is with a local Kubernetes. What the
# cluster keeps, and where, is read back with the `shell` action of the charm.
#
# The tests share one deployment, and go on from where the one before left it.

import re

import jubilant
import pytest
from helpers import s3, shell, wait_until

APP = "swfs"
UNITS = 3

SINGLE = ("/single/single.json", b'{"copies": 1}')
REPLICATED = ("/replicated/replicated.json", b'{"copies": 2}')


@pytest.fixture(scope="module")
def deployed(juju: jubilant.Juju, charm, image: str):
    """Deploy the charm on 3 units, and wait until they are active."""
    juju.deploy(charm, APP, resources={"seaweedfs-image": image}, num_units=UNITS)
    juju.wait(jubilant.all_active, error=jubilant.any_error)


@pytest.fixture(scope="module")
def address(juju: jubilant.Juju, deployed) -> str:
    """Return the address of unit 0, which stays as long as the application does."""
    return juju.status().apps[APP].units[f"{APP}/0"].address


def nodes_of(juju: jubilant.Juju, collection: str) -> dict[int, set[str]]:
    """Return the volume servers that hold each volume of the collection, by volume id."""
    nodes: dict[int, set[str]] = {}
    node = None
    volume = re.compile(rf"\bvolume Id:(\d+), .*Collection:{re.escape(collection)},")
    for line in shell(juju, "volume.list").splitlines():
        if found := re.search(r"DataNode (\S+)", line):
            node = found[1]
        elif node and (found := volume.search(line)):
            nodes.setdefault(int(found[1]), set()).add(node)
    return nodes


def serves(address: str, method: str, path: str, body: bytes = b"") -> bool:
    """Return whether the S3 endpoint accepts the request: it is away while the master restarts."""
    try:
        return s3(address, method, path, body)[0] == 200
    except OSError:
        return False


def cluster_has(juju: jubilant.Juju, unit: str, what: str, number: int) -> bool:
    """Return whether `cluster.ps` says that the cluster has this many of these."""
    return bool(re.search(rf"\* {what} {number}\b", shell(juju, "cluster.ps", unit=unit)))


def master_plan(juju: jubilant.Juju) -> str:
    """Return the pebble plan of the workload of unit 0, which runs the master."""
    return juju.ssh(f"{APP}/0", "/charm/bin/pebble", "plan", container="seaweedfs")


def test_every_unit_joins_the_cluster(juju: jubilant.Juju, deployed):
    def joined() -> bool:
        kinds = ("volume servers", "filers")
        return all(cluster_has(juju, f"{APP}/2", kind, UNITS) for kind in kinds)

    wait_until(joined, "every unit to join the cluster")


def test_new_data_gets_as_many_copies_as_asked(juju: jubilant.Juju, address: str):
    path, body = SINGLE
    assert s3(address, "PUT", "/single")[0] == 200
    assert s3(address, "PUT", path, body)[0] == 200
    wait_until(lambda: bool(nodes_of(juju, "single")), "a volume for the bucket single")

    # The next test removes the unit with the highest number. A volume on unit 0, which stays, is
    # moved to unit 2, so that the removal has a volume with one copy to evacuate.
    [(volume_id, nodes)] = nodes_of(juju, "single").items()
    [node] = nodes
    if node.startswith(f"{APP}-0."):
        target = re.sub(rf"^{APP}-0\.", f"{APP}-2.", node)
        move = f"volume.move -source {node} -target {target} -volumeId {volume_id}"
        shell(juju, f"lock\n{move}\nunlock")
        wait_until(
            lambda: not any(
                n.startswith(f"{APP}-0.") for n in nodes_of(juju, "single").get(volume_id, set())
            ),
            "the volume to move off unit 0",
        )

    juju.config(APP, {"copies": 2})
    # The units are active before, during and after the change: wait for the new layer, then for
    # the hook that replans it to end, so that the next volume is created with 2 copies.
    wait_until(
        lambda: "-master.defaultReplication=001" in master_plan(juju),
        "copies=2 to reach the layer of the master",
    )
    juju.wait(
        lambda status: jubilant.all_active(status) and jubilant.all_agents_idle(status),
        error=jubilant.any_error,
    )

    path, body = REPLICATED
    wait_until(lambda: serves(address, "PUT", "/replicated"), "the S3 endpoint after the restart")
    assert s3(address, "PUT", path, body)[0] == 200
    wait_until(
        lambda: any(len(nodes) == 2 for nodes in nodes_of(juju, "replicated").values()),
        "a volume of the bucket replicated to be on 2 units",
    )


def test_scaling_down_keeps_every_object(juju: jubilant.Juju, address: str):
    def objects_are_read_back():
        for path, body in (SINGLE, REPLICATED):
            assert s3(address, "GET", path) == (200, body.decode())

    juju.remove_unit(APP, num_units=1)
    juju.wait(
        lambda status: len(status.apps[APP].units) == UNITS - 1 and jubilant.all_active(status),
        error=jubilant.any_error,
    )
    objects_are_read_back()

    # Below the copies, the units are blocked: lower them first, as the README says. Wait until
    # the master has restarted with copies=1: removing a unit while it does leaves the
    # evacuation without the master it reports to.
    juju.config(APP, {"copies": 1})
    wait_until(
        lambda: "-master.defaultReplication=000" in master_plan(juju),
        "copies=1 to reach the layer of the master",
    )
    juju.wait(
        lambda status: jubilant.all_active(status) and jubilant.all_agents_idle(status),
        error=jubilant.any_error,
    )
    juju.remove_unit(APP, num_units=1)
    juju.wait(
        lambda status: len(status.apps[APP].units) == 1 and jubilant.all_active(status),
        error=jubilant.any_error,
    )
    objects_are_read_back()
    assert cluster_has(juju, f"{APP}/0", "volume servers", 1)
