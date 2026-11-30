# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Scenario tests of the imperative shell (src/charm.py): each handler fetches facts, calls the
# core and applies the result. The decisions themselves are tested in test_core.py.
#
# Only the network and the clock are faked (`create_bucket`, `wait_for_s3`, `sleep`); Juju and
# Pebble are simulated by `ops.testing`.

import dataclasses
from unittest.mock import patch

import ops
import ops.testing as testing
import pytest

import core
from charm import SeaweedfsK8S

WEED_VERSION = testing.Exec(
    ["/usr/bin/weed", "version"], stdout="version 30GB 3.97 76452ab59 linux amd64"
)

OK = core.HttpReply(200)
REFUSED = core.NoReply("refused")

CHANGE = {
    "id": "1",
    "kind": "replan",
    "summary": "Replan service",
    "status": "Error",
    "ready": True,
    "spawn-time": "2025-01-01T00:00:00Z",
}


def container(can_connect=True, execs=(WEED_VERSION,)):
    return testing.Container("seaweedfs", can_connect=can_connect, execs=set(execs))


@pytest.fixture
def ctx():
    return testing.Context(SeaweedfsK8S)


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


@pytest.fixture
def order(create_bucket, wait_for_s3, probe_s3):
    """Record the order in which the endpoint is waited for and buckets are created."""
    calls = []
    wait_for_s3.side_effect = lambda **_: calls.append("wait") or OK
    probe_s3.side_effect = lambda **_: calls.append("wait") or OK
    create_bucket.side_effect = lambda name: calls.append("create") or OK
    return calls


CONFIG_BUCKET = "config-bucket"


def state(can_connect=True, leader=True, relations=(), config_bucket=CONFIG_BUCKET, **kwargs):
    """Return a state that has a `bucket` config option set, unless `config_bucket` is None."""
    return testing.State(
        containers=[container(can_connect)],
        leader=leader,
        relations=list(relations),
        config={} if config_bucket is None else {"bucket": config_bucket},
        **kwargs,
    )


def s3_relation():
    return testing.Relation("s3-credentials")


def created_buckets(create_bucket):
    return [call.args[0] for call in create_bucket.call_args_list]


# --- Buckets are reconciled on the events that may change them -----------------------------


@pytest.mark.parametrize(
    "event", ["update_status", "config_changed", "leader_elected", "upgrade_charm"]
)
def test_config_bucket_is_created_on_unrelated_events(ctx, create_bucket, event):
    out = ctx.run(getattr(ctx.on, event)(), state())

    assert created_buckets(create_bucket) == [CONFIG_BUCKET]
    assert out.unit_status == ops.ActiveStatus()


@pytest.mark.parametrize("event", ["install", "start", "stop"])
def test_buckets_are_left_alone_by_events_that_cannot_change_them(
    ctx, create_bucket, sleep, event
):
    ctx.run(getattr(ctx.on, event)(), state())

    create_bucket.assert_not_called()
    sleep.assert_not_called()


def test_relation_data_is_published_when_the_relation_is_created(ctx):
    relation = s3_relation()

    out = ctx.run(
        ctx.on.relation_created(relation), state(relations=[relation], config_bucket=None)
    )

    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"


def test_config_bucket_name_follows_the_config_option(ctx, create_bucket):
    ctx.run(ctx.on.config_changed(), state(config_bucket="my-bucket"))

    assert created_buckets(create_bucket) == ["my-bucket"]


def test_relation_data_is_published_by_an_unrelated_event(ctx):
    relation = s3_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[relation], config_bucket=None))

    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"
    assert data["access-key"] == "placeholder"
    assert data["secret-key"] == "placeholder"
    assert data["endpoint"].startswith("http://") and data["endpoint"].endswith(":8333")


def requesting_relation(bucket="mimir-data"):
    return testing.Relation("s3-credentials", remote_app_data={"bucket": bucket})


def test_the_bucket_a_requirer_asks_for_is_created_in_addition_and_published(ctx, create_bucket):
    relation = requesting_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[relation], config_bucket=None))

    assert created_buckets(create_bucket) == [f"s3-credentials-{relation.id}", "mimir-data"]
    assert out.get_relation(relation.id).local_app_data["bucket"] == "mimir-data"


def test_the_config_bucket_is_published_over_the_one_a_requirer_asks_for(ctx, create_bucket):
    relation = requesting_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[relation]))

    assert created_buckets(create_bucket) == [
        CONFIG_BUCKET,
        f"s3-credentials-{relation.id}",
        "mimir-data",
    ]
    assert out.get_relation(relation.id).local_app_data["bucket"] == CONFIG_BUCKET


def test_a_request_is_met_as_soon_as_the_requirer_makes_it(ctx, create_bucket):
    relation = requesting_relation()

    out = ctx.run(
        ctx.on.relation_changed(relation), state(relations=[relation], config_bucket=None)
    )

    assert "mimir-data" in created_buckets(create_bucket)
    assert out.get_relation(relation.id).local_app_data["bucket"] == "mimir-data"


def test_the_relation_data_holds_only_the_keys_of_the_interface(ctx):
    relation = requesting_relation()

    out = ctx.run(
        ctx.on.relation_changed(relation), state(relations=[relation], config_bucket=None)
    )

    assert set(out.get_relation(relation.id).local_app_data) == {
        "access-key",
        "bucket",
        "endpoint",
        "secret-key",
    }


def test_the_bucket_a_relation_gets_follows_the_config_option(ctx):
    relation = requesting_relation()

    asked = ctx.run(ctx.on.update_status(), state(relations=[relation], config_bucket=None))
    configured = ctx.run(
        ctx.on.config_changed(), dataclasses.replace(asked, config={"bucket": CONFIG_BUCKET})
    )
    reset = ctx.run(ctx.on.config_changed(), dataclasses.replace(configured, config={}))

    def published(out):
        return out.get_relation(relation.id).local_app_data["bucket"]

    assert published(asked) == "mimir-data"
    assert published(configured) == CONFIG_BUCKET
    assert published(reset) == "mimir-data"


def test_an_invalid_requested_bucket_name_is_reported_not_sent(ctx, create_bucket):
    relation = requesting_relation("My Bucket")

    out = ctx.run(ctx.on.update_status(), state(relations=[relation], config_bucket=None))

    assert created_buckets(create_bucket) == [f"s3-credentials-{relation.id}"]
    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"
    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert out.unit_status.message.startswith("Invalid bucket name 'My Bucket'")


@pytest.mark.parametrize("config_bucket", [None, ""])
def test_without_a_config_bucket_nor_a_relation_there_is_nothing_to_create(
    ctx, create_bucket, config_bucket
):
    out = ctx.run(ctx.on.update_status(), state(config_bucket=config_bucket))

    create_bucket.assert_not_called()
    assert out.unit_status == ops.ActiveStatus()


def test_each_relation_gets_its_own_bucket(ctx, create_bucket):
    first, second = s3_relation(), s3_relation()

    out = ctx.run(
        ctx.on.update_status(), state(relations=[first, second], config_bucket=None)
    )

    # The relations come in no particular order.
    assert sorted(created_buckets(create_bucket)) == sorted(
        [f"s3-credentials-{first.id}", f"s3-credentials-{second.id}"]
    )
    assert out.get_relation(first.id).local_app_data["bucket"] == f"s3-credentials-{first.id}"
    assert out.get_relation(second.id).local_app_data["bucket"] == f"s3-credentials-{second.id}"


def test_departing_relation_gets_no_bucket_and_no_data(ctx, create_bucket):
    relation = s3_relation()

    out = ctx.run(ctx.on.relation_broken(relation), state(relations=[relation]))

    assert created_buckets(create_bucket) == [CONFIG_BUCKET]
    assert out.get_relation(relation.id).local_app_data == {}


def test_an_invalid_bucket_name_is_reported_not_sent(ctx, create_bucket):
    relation = s3_relation()

    out = ctx.run(
        ctx.on.update_status(),
        state(relations=[relation], config_bucket="my bucket"),
    )

    assert created_buckets(create_bucket) == [f"s3-credentials-{relation.id}"]
    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"
    assert isinstance(out.unit_status, ops.BlockedStatus)
    assert out.unit_status.message.startswith("Invalid bucket name 'my bucket'")


# --- The workload is restored only when it may be gone -------------------------------------


@pytest.mark.parametrize("event", ["leader_elected", "upgrade_charm"])
def test_workload_is_configured_by_workload_events(ctx, wait_for_s3, event):
    out = ctx.run(getattr(ctx.on, event)(), state())

    seaweedfs = out.get_container("seaweedfs")
    assert (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists()
    assert "seaweedfs" in seaweedfs.layers
    assert out.workload_version == "3.97"
    wait_for_s3.assert_called_once_with()


@pytest.mark.parametrize("event", ["update_status", "config_changed"])
def test_the_workload_is_left_alone_by_bucket_events(
    ctx, create_bucket, wait_for_s3, probe_s3, event
):
    out = ctx.run(getattr(ctx.on, event)(), state())

    seaweedfs = out.get_container("seaweedfs")
    assert seaweedfs.layers == {}
    assert not (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists()
    assert out.workload_version == ""
    assert created_buckets(create_bucket) == [CONFIG_BUCKET]
    probe_s3.assert_called_once_with()  # one look, not a 30 s wait
    wait_for_s3.assert_not_called()


def test_what_an_admin_did_to_the_workload_survives_update_status(ctx):
    started = ctx.run(ctx.on.pebble_ready(container()), state())
    seaweedfs = started.get_container("seaweedfs")
    stopped = dataclasses.replace(
        seaweedfs, service_statuses={"seaweedfs": ops.pebble.ServiceStatus.INACTIVE}
    )

    out = ctx.run(ctx.on.update_status(), dataclasses.replace(started, containers=[stopped]))

    status = out.get_container("seaweedfs").service_statuses["seaweedfs"]
    assert status == ops.pebble.ServiceStatus.INACTIVE


def test_the_reconcile_action_restores_what_an_admin_did_to_the_workload(ctx):
    started = ctx.run(ctx.on.pebble_ready(container()), state())
    seaweedfs = started.get_container("seaweedfs")
    stopped = dataclasses.replace(
        seaweedfs, service_statuses={"seaweedfs": ops.pebble.ServiceStatus.INACTIVE}
    )

    out = ctx.run(ctx.on.action("reconcile"), dataclasses.replace(started, containers=[stopped]))

    status = out.get_container("seaweedfs").service_statuses["seaweedfs"]
    assert status == ops.pebble.ServiceStatus.ACTIVE


def test_a_changed_proxy_reaches_the_workload_with_the_reconcile_action(ctx, monkeypatch):
    first = ctx.run(ctx.on.pebble_ready(container()), state())
    monkeypatch.setenv("JUJU_CHARM_HTTPS_PROXY", "https://proxy:1")

    second = ctx.run(ctx.on.action("reconcile"), first)

    env = second.get_container("seaweedfs").layers["seaweedfs"].services["seaweedfs"].environment
    assert env["https_proxy"] == "https://proxy:1"


@pytest.mark.parametrize("event", ["pebble_check_failed", "pebble_check_recovered"])
def test_a_pebble_check_change_creates_the_buckets(ctx, create_bucket, event):
    check = testing.CheckInfo("s3-online", level=ops.pebble.CheckLevel.READY)
    layer = ops.pebble.Layer(
        {
            "checks": {
                "s3-online": {
                    "override": "replace",
                    "level": "ready",
                    "startup": "enabled",
                    "threshold": 3,
                    "http": {"url": "http://localhost:8333"},
                }
            }
        }
    )
    seaweedfs = testing.Container(
        "seaweedfs",
        can_connect=True,
        execs=frozenset({WEED_VERSION}),
        layers={"s3": layer},
        check_infos=frozenset({check}),
    )

    ctx.run(
        getattr(ctx.on, event)(seaweedfs, info=check),
        testing.State(containers=[seaweedfs], leader=True, config={"bucket": CONFIG_BUCKET}),
    )

    assert created_buckets(create_bucket) == [CONFIG_BUCKET]


# --- Scaling is not supported --------------------------------------------------------------


@pytest.mark.parametrize("event", ["update_status", "config_changed", "leader_elected"])
def test_non_leader_does_nothing_and_is_blocked(ctx, create_bucket, event):
    relation = s3_relation()

    out = ctx.run(getattr(ctx.on, event)(), state(leader=False, relations=[relation]))

    create_bucket.assert_not_called()
    assert out.get_relation(relation.id).local_app_data == {}
    assert out.unit_status == ops.BlockedStatus("Idle: only the leader unit is active")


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
    with pytest.raises(testing.ActionFailed, match="Idle: only the leader unit is active"):
        ctx.run(ctx.on.action("reconcile"), state(leader=False))

    create_bucket.assert_not_called()


@pytest.mark.parametrize("leader", [True, False])
def test_a_scaled_out_application_is_blocked_on_every_unit(ctx, create_bucket, leader):
    relation = s3_relation()

    out = ctx.run(
        ctx.on.update_status(),
        state(leader=leader, relations=[relation], planned_units=2),
    )

    create_bucket.assert_not_called()
    assert out.get_container("seaweedfs").layers == {}
    assert out.get_relation(relation.id).local_app_data == {}
    assert out.unit_status == ops.BlockedStatus("Scaling not supported: scale to 1 unit")


def test_a_scaled_out_leader_cannot_reconcile_the_workload(ctx, create_bucket):
    with pytest.raises(testing.ActionFailed, match="scale to 1 unit"):
        ctx.run(ctx.on.action("reconcile"), state(planned_units=2))

    create_bucket.assert_not_called()


# --- Status and retries --------------------------------------------------------------------


def test_status_is_waiting_without_pebble(ctx, create_bucket):
    out = ctx.run(ctx.on.update_status(), state(can_connect=False))

    create_bucket.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("Waiting for Pebble")


def test_existing_bucket_is_not_an_error(ctx, create_bucket):
    create_bucket.return_value = core.HttpReply(409)

    out = ctx.run(ctx.on.update_status(), state())

    assert out.unit_status == ops.ActiveStatus()


def test_a_stale_failure_status_is_replaced_on_the_next_hook(ctx):
    out = ctx.run(ctx.on.update_status(), state(unit_status=ops.BlockedStatus("old problem")))

    assert out.unit_status == ops.ActiveStatus()


@pytest.mark.parametrize(
    "status",
    [
        ops.WaitingStatus("S3 endpoint unreachable: refused"),
        ops.BlockedStatus("Cannot create bucket 'b': HTTP 403"),
        ops.ActiveStatus(),
    ],
)
def test_a_hook_that_does_not_reconcile_keeps_the_previous_status(ctx, create_bucket, status):
    out = ctx.run(ctx.on.stop(), state(unit_status=status))

    create_bucket.assert_not_called()
    assert out.unit_status == status


# --- Failures are logged -------------------------------------------------------------------


def test_bucket_failures_are_logged_once_per_hook(ctx, create_bucket):
    create_bucket.return_value = REFUSED

    ctx.run(ctx.on.update_status(), state(relations=[s3_relation(), s3_relation()]))

    warnings = [
        line.message
        for line in ctx.juju_log
        if line.level == "WARNING" and "Bucket failures" in line.message
    ]
    assert warnings == ["Bucket failures: S3 endpoint unreachable: refused"]


def test_nothing_is_logged_when_the_buckets_are_fine(ctx):
    ctx.run(ctx.on.update_status(), state())

    assert not [line for line in ctx.juju_log if line.level == "WARNING"]


def test_unreachable_endpoint_is_retried_three_times_then_waited_for(ctx, create_bucket, sleep):
    create_bucket.return_value = REFUSED

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 4  # the first attempt, then 3 retries
    assert sleep.call_count == 3
    assert out.unit_status == ops.WaitingStatus("S3 endpoint unreachable: refused")


def test_status_is_maintenance_while_retrying(ctx, create_bucket):
    create_bucket.return_value = REFUSED

    ctx.run(ctx.on.update_status(), state())

    retrying = [s for s in ctx.unit_status_history if isinstance(s, ops.MaintenanceStatus)]
    assert retrying == [
        ops.MaintenanceStatus("Retrying bucket creation (1/3)"),
        ops.MaintenanceStatus("Retrying bucket creation (2/3)"),
        ops.MaintenanceStatus("Retrying bucket creation (3/3)"),
    ]


def test_retry_stops_as_soon_as_the_endpoint_answers(ctx, create_bucket, sleep):
    create_bucket.side_effect = [REFUSED, OK]

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 2
    assert sleep.call_count == 1
    assert out.unit_status == ops.ActiveStatus()


def test_only_the_buckets_that_failed_are_retried_and_reported(ctx, create_bucket):
    ok, broken = s3_relation(), s3_relation()
    ok_name, broken_name = f"s3-credentials-{ok.id}", f"s3-credentials-{broken.id}"

    def create(name):
        return core.NoReply("timed out") if name == broken_name else OK

    create_bucket.side_effect = create

    out = ctx.run(ctx.on.update_status(), state(relations=[ok, broken], config_bucket=None))

    created = created_buckets(create_bucket)
    # The relations come in no particular order, but the failed one is the only one retried.
    assert sorted(created[:2]) == sorted([ok_name, broken_name])
    assert created[2:] == [broken_name] * 3
    assert out.get_relation(ok.id).local_app_data["bucket"] == ok_name
    assert out.get_relation(broken.id).local_app_data == {}
    assert out.unit_status == ops.WaitingStatus("S3 endpoint unreachable: timed out")


def test_a_bucket_that_heals_on_retry_is_published(ctx, create_bucket):
    relation = s3_relation()
    create_bucket.side_effect = [REFUSED, OK]

    out = ctx.run(ctx.on.update_status(), state(relations=[relation], config_bucket=None))

    assert created_buckets(create_bucket) == [f"s3-credentials-{relation.id}"] * 2
    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"
    assert out.unit_status == ops.ActiveStatus()


def test_server_error_is_retried_and_waited_for(ctx, create_bucket):
    create_bucket.return_value = core.HttpReply(503)

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 4
    message = f"Cannot create bucket '{CONFIG_BUCKET}': HTTP 503"
    assert out.unit_status == ops.WaitingStatus(message)


def test_refusal_is_not_retried_and_needs_an_admin(ctx, create_bucket, sleep):
    create_bucket.return_value = core.HttpReply(403)

    out = ctx.run(ctx.on.update_status(), state())

    assert len(create_bucket.call_args_list) == 1
    sleep.assert_not_called()
    message = f"Cannot create bucket '{CONFIG_BUCKET}': HTTP 403"
    assert out.unit_status == ops.BlockedStatus(message)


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


def test_buckets_are_created_after_the_workload_serves_on_pebble_ready(ctx, order):
    ctx.run(ctx.on.pebble_ready(container()), state())

    assert order == ["wait", "create"]


def test_buckets_are_created_after_the_workload_serves_on_workload_events(ctx, order):
    ctx.run(ctx.on.leader_elected(), state())

    assert order == ["wait", "create"]


def test_pebble_ready_publishes_relation_data(ctx):
    relation = s3_relation()

    out = ctx.run(
        ctx.on.pebble_ready(container()), state(relations=[relation], config_bucket=None)
    )

    data = out.get_relation(relation.id).local_app_data
    assert data["bucket"] == f"s3-credentials-{relation.id}"


def test_pebble_ready_waits_instead_of_erroring_when_the_endpoint_is_unreachable(
    ctx, create_bucket
):
    create_bucket.return_value = REFUSED

    out = ctx.run(ctx.on.pebble_ready(container()), state())

    assert out.unit_status == ops.WaitingStatus("S3 endpoint unreachable: refused")


def test_buckets_are_not_attempted_when_the_endpoint_never_came_up(
    ctx, create_bucket, probe_s3, sleep
):
    probe_s3.return_value = REFUSED

    out = ctx.run(ctx.on.update_status(), state(relations=[s3_relation(), s3_relation()]))

    create_bucket.assert_not_called()
    sleep.assert_not_called()
    assert out.unit_status == ops.WaitingStatus("S3 endpoint unreachable: refused")


def test_no_relation_data_is_published_when_the_endpoint_never_came_up(ctx, probe_s3):
    probe_s3.return_value = REFUSED
    relation = s3_relation()

    out = ctx.run(ctx.on.update_status(), state(relations=[relation]))

    assert "bucket" not in out.get_relation(relation.id).local_app_data


def test_reconcile_action_fails_without_trying_when_the_endpoint_never_came_up(
    ctx, create_bucket, wait_for_s3
):
    wait_for_s3.return_value = REFUSED

    with pytest.raises(testing.ActionFailed, match="S3 endpoint unreachable: refused"):
        ctx.run(ctx.on.action("reconcile"), state())

    create_bucket.assert_not_called()


def test_an_invalid_bucket_name_is_still_reported_when_the_endpoint_never_came_up(
    ctx, probe_s3
):
    probe_s3.return_value = REFUSED

    out = ctx.run(ctx.on.update_status(), state(config_bucket="not valid!"))

    assert isinstance(out.unit_status, ops.BlockedStatus)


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


@pytest.mark.parametrize(
    "error",
    [
        ops.pebble.ChangeError("boom", ops.pebble.Change.from_dict(CHANGE)),
        ops.pebble.TimeoutError("took too long"),
        ops.pebble.ConnectionError("pebble went away"),
    ],
)
def test_workload_version_failures_do_not_stop_the_reconcile(ctx, create_bucket, error):
    with patch("ops.model.Container.exec", side_effect=error):
        out = ctx.run(ctx.on.pebble_ready(container()), state())

    assert out.workload_version == ""
    assert "seaweedfs" in out.get_container("seaweedfs").layers
    assert created_buckets(create_bucket) == [CONFIG_BUCKET]
    assert out.unit_status == ops.ActiveStatus()


# --- The workload fails to start -----------------------------------------------------------


def failing_replan():
    error = ops.pebble.ChangeError(
        'cannot perform the following tasks:\n- Start service "seaweedfs" (exited quickly)',
        ops.pebble.Change.from_dict(CHANGE),
    )
    return patch("ops.model.Container.replan", side_effect=error)


def test_a_workload_that_fails_to_start_is_blocked_with_the_reason(
    ctx, create_bucket, wait_for_s3
):
    with failing_replan():
        out = ctx.run(ctx.on.pebble_ready(container()), state(relations=[s3_relation()]))

    assert out.unit_status == ops.BlockedStatus(
        'Workload failed to start: cannot perform the following tasks: - Start service "seaweedfs"'
        " (exited quickly)"
    )
    create_bucket.assert_not_called()
    wait_for_s3.assert_not_called()


def test_a_workload_that_fails_to_start_has_no_version(ctx):
    with failing_replan():
        out = ctx.run(ctx.on.pebble_ready(container()), state())

    assert out.workload_version == ""


def test_the_reconcile_action_fails_when_the_workload_fails_to_start(ctx, create_bucket):
    with failing_replan():
        with pytest.raises(testing.ActionFailed, match="Workload failed to start"):
            ctx.run(ctx.on.action("reconcile"), state())

    create_bucket.assert_not_called()


def test_a_workload_that_starts_again_is_active(ctx):
    with failing_replan():
        blocked = ctx.run(ctx.on.pebble_ready(container()), state())

    out = ctx.run(ctx.on.pebble_ready(blocked.get_container("seaweedfs")), blocked)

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


def test_the_reconcile_action_reports_the_buckets_it_left_in_place(ctx):
    relation = requesting_relation()

    ctx.run(ctx.on.action("reconcile"), state(relations=[relation]))

    assert ctx.action_results == {
        "buckets": f"{CONFIG_BUCKET}, s3-credentials-{relation.id}, mimir-data"
    }


def test_reconcile_action_waits_for_the_restarted_workload(ctx, order):
    ctx.run(ctx.on.action("reconcile"), state())

    assert order == ["wait", "create"]


def test_reconcile_action_fails_with_the_reason(ctx, create_bucket):
    create_bucket.return_value = REFUSED

    with pytest.raises(testing.ActionFailed, match="S3 endpoint unreachable: refused"):
        ctx.run(ctx.on.action("reconcile"), state())


def test_reconcile_action_shows_the_status_even_when_it_fails(ctx, create_bucket):
    create_bucket.return_value = REFUSED

    with pytest.raises(testing.ActionFailed) as failed:
        ctx.run(ctx.on.action("reconcile"), state(unit_status=ops.ActiveStatus()))

    assert failed.value.state.unit_status == ops.WaitingStatus(
        "S3 endpoint unreachable: refused"
    )


def test_reconcile_action_fails_without_pebble(ctx):
    with pytest.raises(testing.ActionFailed, match="Waiting for Pebble"):
        ctx.run(ctx.on.action("reconcile"), state(can_connect=False))


# --- shell action --------------------------------------------------------------------------

WEED_SHELL = ("/usr/bin/weed", "shell", "-master=localhost:9333", "-filer=localhost:8888")


def shell_state(can_connect=True, leader=True, planned_units=1, **weed_shell):
    execs = (WEED_VERSION, testing.Exec(WEED_SHELL, **weed_shell))
    return testing.State(
        containers=[container(can_connect, execs)],
        leader=leader,
        planned_units=planned_units,
    )


def run_shell(ctx, command, **kwargs):
    return ctx.run(ctx.on.action("shell", params={"command": command}), shell_state(**kwargs))


def test_the_shell_action_types_the_commands_into_weed_shell_and_returns_what_it_printed(ctx):
    run_shell(
        ctx,
        "fs.tree /buckets\n\nfs.du /buckets",
        stdout="master: localhost:9333 filer: localhost:8888\n"
        "> buckets\n└──default-bucket\n> block:   1 logical size: 92 /buckets\n> ",
    )

    assert ctx.action_results == {
        "output": "buckets\n└──default-bucket\nblock:   1 logical size: 92 /buckets"
    }
    [session] = ctx.exec_history["seaweedfs"]
    assert session.command == list(WEED_SHELL)
    assert session.stdin == "fs.tree /buckets\nfs.du /buckets\n"


def test_the_shell_action_returns_the_messages_apart_from_the_output(ctx):
    run_shell(
        ctx,
        "bogus",
        stdout="master: localhost:9333 filer: localhost:8888\n> > ",
        stderr="I1130 08:16:12.522555 masterclient.go:230 redirected\n.unknown command: bogus\n",
    )

    assert ctx.action_results == {"output": "", "messages": "unknown command: bogus"}


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"leader": False}, "Idle: only the leader unit is active"),
        ({"planned_units": 2}, "scale to 1 unit"),
        ({"can_connect": False}, "Waiting for Pebble"),
    ],
)
def test_the_shell_action_does_not_run_where_the_workload_is_not_the_charms_to_run(
    ctx, kwargs, reason
):
    with pytest.raises(testing.ActionFailed, match=reason):
        run_shell(ctx, "fs.ls /buckets", **kwargs)

    assert not ctx.exec_history.get("seaweedfs")


def test_the_shell_action_fails_without_a_command(ctx):
    with pytest.raises(testing.ActionFailed, match="No command given"):
        run_shell(ctx, "  \n")

    assert not ctx.exec_history.get("seaweedfs")


def test_the_shell_action_fails_when_weed_shell_exits_with_an_error(ctx):
    with pytest.raises(testing.ActionFailed, match="weed shell failed: .*exit code 1"):
        run_shell(ctx, "fs.ls /buckets", return_code=1, stderr="boom")


def test_the_shell_action_fails_when_pebble_cannot_run_it(ctx):
    error = ops.pebble.APIError({}, 500, "Internal Server Error", "boom")

    with patch("ops.model.Container.exec", side_effect=error):
        with pytest.raises(testing.ActionFailed, match="weed shell failed: .*boom"):
            run_shell(ctx, "fs.ls /buckets")
