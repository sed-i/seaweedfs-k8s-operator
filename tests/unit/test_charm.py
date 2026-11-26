# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Scenario tests of the imperative shell (src/charm.py): each handler fetches facts, calls the
# core and applies the result. The decisions themselves are tested in test_core.py.
#
# Only the network and the clock are faked (`create_bucket`, `wait_for_s3`, `sleep`); Juju and
# Pebble are simulated by `ops.testing`.

from unittest.mock import MagicMock, patch

import ops
import ops.testing as testing
import pytest

from charm import SeaweedfsK8S

WEED_VERSION = testing.Exec(
    ["/usr/bin/weed", "version"], stdout="version 30GB 3.97 76452ab59 linux amd64"
)


def reply(status=200):
    return MagicMock(status=status)


def container(can_connect=True, execs=(WEED_VERSION,)):
    return testing.Container("seaweedfs", can_connect=can_connect, execs=set(execs))


@pytest.fixture
def ctx():
    return testing.Context(SeaweedfsK8S)


@pytest.fixture(autouse=True)
def create_bucket():
    """Accept every bucket at the S3 endpoint; never reach the network."""
    with patch("charm.create_bucket", return_value=reply(200)) as mock:
        yield mock


@pytest.fixture(autouse=True)
def wait_for_s3():
    """Report the S3 endpoint as up by the time `pebble-ready` asks."""
    with patch("charm.wait_for_s3") as mock:
        yield mock


@pytest.fixture(autouse=True)
def sleep():
    """Do not really wait between bucket creation retries."""
    with patch("charm.sleep") as mock:
        yield mock


def state(can_connect=True, leader=True, relations=(), **kwargs):
    return testing.State(
        containers=[container(can_connect)],
        leader=leader,
        relations=list(relations),
        **kwargs,
    )


def s3_relation():
    return testing.Relation("s3-credentials")


def created_buckets(create_bucket):
    return [call.args[0] for call in create_bucket.call_args_list]


# --- Buckets are reconciled on (nearly) every event ----------------------------------------

@pytest.mark.parametrize("event", ["update_status", "config_changed", "leader_elected", "start"])
def test_config_bucket_is_created_on_unrelated_events(ctx, create_bucket, event):
    out = ctx.run(getattr(ctx.on, event)(), state())

    assert created_buckets(create_bucket) == ["default-bucket"]
    assert out.unit_status == ops.ActiveStatus()


def test_config_bucket_name_follows_the_config_option(ctx, create_bucket):
    ctx.run(ctx.on.config_changed(), state(config={"bucket": "my-bucket"}))

    assert created_buckets(create_bucket) == ["my-bucket"]


def test_relation_data_is_published_by_an_unrelated_event(ctx):
    relation = s3_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[relation]))

    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"
    assert data["access-key"] == "placeholder"
    assert data["secret-key"] == "placeholder"
    assert data["endpoint"].startswith("http://") and data["endpoint"].endswith(":8333")


def test_each_relation_gets_its_own_bucket(ctx, create_bucket):
    first, second = s3_relation(), s3_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[first, second]))

    assert created_buckets(create_bucket) == [
        "default-bucket",
        f"s3-credentials-{first.id}",
        f"s3-credentials-{second.id}",
    ]
    assert out.get_relation(first.id).local_app_data["bucket"] == f"s3-credentials-{first.id}"
    assert out.get_relation(second.id).local_app_data["bucket"] == f"s3-credentials-{second.id}"


def test_departing_relation_gets_no_bucket_and_no_data(ctx, create_bucket):
    relation = s3_relation()

    out = ctx.run(ctx.on.relation_broken(relation), state(relations=[relation]))

    assert created_buckets(create_bucket) == ["default-bucket"]
    assert out.get_relation(relation.id).local_app_data == {}


# --- Scaling is not supported --------------------------------------------------------------


@pytest.mark.parametrize("event", ["update_status", "config_changed", "leader_elected"])
def test_non_leader_does_nothing_and_is_blocked(ctx, create_bucket, event):
    relation = s3_relation()

    out = ctx.run(getattr(ctx.on, event)(), state(leader=False, relations=[relation]))

    create_bucket.assert_not_called()
    assert out.get_relation(relation.id).local_app_data == {}
    assert out.unit_status == ops.BlockedStatus(
        "Scaling not supported: only the leader unit is active"
    )


def test_non_leader_does_not_configure_the_workload_on_pebble_ready(
    ctx, create_bucket, wait_for_s3
):
    out = ctx.run(ctx.on.pebble_ready(container()), state(leader=False))

    seaweedfs = out.get_container("seaweedfs")
    assert seaweedfs.layers == {}
    assert not (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists()
    assert out.workload_version == ""
    wait_for_s3.assert_not_called()
    create_bucket.assert_not_called()


def test_non_leader_cannot_reconcile_the_workload(ctx, create_bucket):
    with pytest.raises(testing.ActionFailed, match="Scaling not supported"):
        ctx.run(ctx.on.action("reconcile"), state(leader=False))

    create_bucket.assert_not_called()


# --- Status and retries --------------------------------------------------------------------


def test_status_is_waiting_without_pebble(ctx, create_bucket):
    out = ctx.run(ctx.on.update_status(), state(can_connect=False))

    create_bucket.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("Waiting for Pebble")


def test_existing_bucket_is_not_an_error(ctx, create_bucket):
    create_bucket.return_value = reply(409)

    out = ctx.run(ctx.on.update_status(), state())

    assert out.unit_status == ops.ActiveStatus()


def test_a_stale_failure_status_is_replaced_on_the_next_hook(ctx):
    out = ctx.run(ctx.on.update_status(), state(unit_status=ops.BlockedStatus("old problem")))

    assert out.unit_status == ops.ActiveStatus()


def test_bucket_creation_is_retried_three_times_then_blocks(ctx, create_bucket, sleep):
    create_bucket.side_effect = ConnectionRefusedError("refused")

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 4  # the first attempt, then 3 retries
    assert sleep.call_count == 3
    assert out.unit_status == ops.BlockedStatus("S3 endpoint unreachable: refused")


def test_status_is_maintenance_while_retrying(ctx, create_bucket):
    create_bucket.side_effect = ConnectionRefusedError("refused")

    ctx.run(ctx.on.update_status(), state())

    retrying = [s for s in ctx.unit_status_history if isinstance(s, ops.MaintenanceStatus)]
    assert retrying == [
        ops.MaintenanceStatus("Retrying bucket creation (1/3)"),
        ops.MaintenanceStatus("Retrying bucket creation (2/3)"),
        ops.MaintenanceStatus("Retrying bucket creation (3/3)"),
    ]


def test_retry_stops_as_soon_as_the_endpoint_answers(ctx, create_bucket, sleep):
    create_bucket.side_effect = [ConnectionRefusedError("refused"), reply(200)]

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 2
    assert sleep.call_count == 1
    assert out.unit_status == ops.ActiveStatus()


def test_only_the_buckets_that_failed_are_reported_after_the_retries(ctx, create_bucket):
    ok, broken = s3_relation(), s3_relation()

    def create(name):
        if name == f"s3-credentials-{broken.id}":
            raise TimeoutError("timed out")
        return reply(200)

    create_bucket.side_effect = create

    out = ctx.run(ctx.on.update_status(), state(relations=[ok, broken]))

    assert out.get_relation(ok.id).local_app_data["bucket"] == f"s3-credentials-{ok.id}"
    assert out.get_relation(broken.id).local_app_data == {}
    assert out.unit_status == ops.BlockedStatus("S3 endpoint unreachable: timed out")


@pytest.mark.parametrize("error", [TimeoutError("timed out"), OSError("no route")])
def test_any_network_error_is_reported_not_raised(ctx, create_bucket, error):
    create_bucket.side_effect = error

    out = ctx.run(ctx.on.update_status(), state())

    assert isinstance(out.unit_status, ops.BlockedStatus)


def test_http_error_is_reported_in_the_status(ctx, create_bucket):
    create_bucket.return_value = reply(500)

    out = ctx.run(ctx.on.update_status(), state())

    assert out.unit_status == ops.BlockedStatus("Cannot create bucket 'default-bucket': HTTP 500")


# --- pebble-ready --------------------------------------------------------------------------


def test_pebble_ready_configures_and_starts_the_workload(ctx):
    out = ctx.run(ctx.on.pebble_ready(container()), state())

    seaweedfs = out.get_container("seaweedfs")
    assert (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists()
    assert "seaweedfs" in seaweedfs.layers
    assert seaweedfs.service_statuses["seaweedfs"] == ops.pebble.ServiceStatus.ACTIVE
    assert out.workload_version == "3.97"
    assert out.unit_status == ops.ActiveStatus()


def test_pebble_ready_passes_the_proxy_settings_to_the_workload(ctx, monkeypatch):
    monkeypatch.setenv("JUJU_CHARM_HTTPS_PROXY", "https://proxy:1")
    monkeypatch.setenv("JUJU_CHARM_NO_PROXY", "a,b")

    out = ctx.run(ctx.on.pebble_ready(container()), state())

    env = out.get_container("seaweedfs").layers["seaweedfs"].services["seaweedfs"].environment
    assert env["https_proxy"] == "https://proxy:1"
    assert env["no_proxy"] == "a,b"
    assert env["http_proxy"] == ""


def test_pebble_ready_layer_is_stable_across_runs(ctx):
    first = ctx.run(ctx.on.pebble_ready(container()), state())
    second = ctx.run(ctx.on.pebble_ready(first.get_container("seaweedfs")), first)

    assert first.get_container("seaweedfs").layers == second.get_container("seaweedfs").layers


def test_leader_waits_for_the_endpoint_before_creating_buckets(ctx, create_bucket, wait_for_s3):
    order = []
    wait_for_s3.side_effect = lambda: order.append("wait")
    create_bucket.side_effect = lambda name: order.append("create") or reply(200)

    ctx.run(ctx.on.pebble_ready(container()), state())

    assert order == ["wait", "create"]


def test_pebble_ready_publishes_relation_data(ctx):
    relation = s3_relation()

    out = ctx.run(ctx.on.pebble_ready(container()), state(relations=[relation]))

    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"


def test_pebble_ready_errors_out_so_that_juju_retries(ctx, create_bucket):
    create_bucket.side_effect = ConnectionRefusedError("refused")

    with pytest.raises(testing.errors.UncaughtCharmError, match="Provisioning failed"):
        ctx.run(ctx.on.pebble_ready(container()), state())


# --- Workload version ----------------------------------------------------------------------


def test_workload_version_is_empty_when_pebble_fails_to_run_weed(ctx):
    error = ops.pebble.APIError({}, 500, "Internal Server Error", "boom")

    with patch("ops.model.Container.exec", side_effect=error):
        out = ctx.run(ctx.on.pebble_ready(container()), state())

    assert out.workload_version == ""
    assert out.unit_status == ops.ActiveStatus()


def test_workload_version_is_empty_when_weed_exits_with_an_error(ctx):
    failing = container(execs=[testing.Exec(["/usr/bin/weed", "version"], return_code=1)])

    out = ctx.run(ctx.on.pebble_ready(failing), testing.State(containers=[failing], leader=True))

    assert out.workload_version == ""
    assert "seaweedfs" in out.get_container("seaweedfs").layers
    assert out.unit_status == ops.ActiveStatus()


# --- reconcile action ----------------------------------------------------------------------


def test_reconcile_action_rebuilds_the_workload_and_the_buckets(ctx):
    relation = s3_relation()

    out = ctx.run(ctx.on.action("reconcile"), state(relations=[relation]))

    seaweedfs = out.get_container("seaweedfs")
    assert (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists()
    assert "seaweedfs" in seaweedfs.layers
    assert out.workload_version == "3.97"
    assert out.get_relation(relation.id).local_app_data["bucket"]
    assert out.unit_status == ops.ActiveStatus()


def test_reconcile_action_fails_with_the_reason(ctx, create_bucket):
    create_bucket.side_effect = ConnectionRefusedError("refused")

    with pytest.raises(testing.ActionFailed, match="S3 endpoint unreachable: refused"):
        ctx.run(ctx.on.action("reconcile"), state())


def test_reconcile_action_fails_without_pebble(ctx):
    with pytest.raises(testing.ActionFailed, match="Waiting for Pebble"):
        ctx.run(ctx.on.action("reconcile"), state(can_connect=False))
