# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Tests of the functional core (src/core.py): plain input -> output, no mocks, no `ops` runtime.

import hashlib

import pytest
from ops.pebble import Layer

import core

PROXY = core.ProxyEnv(https="https://proxy:1", http="http://proxy:2", no_proxy="a,b")


# --- Workload plan -------------------------------------------------------------------------


def test_workload_plan_paths_and_label():
    plan = core.plan_workload(PROXY)
    assert plan.config_path == "/config/s3.json"
    assert plan.layer_label == "seaweedfs"


def test_workload_layer_is_a_valid_pebble_layer():
    layer = Layer(core.plan_workload(PROXY).layer)
    assert list(layer.services) == ["seaweedfs"]
    assert list(layer.checks) == ["s3-online"]


def test_workload_command_uses_the_config_and_storage_paths():
    command = core.plan_workload(PROXY).layer["services"]["seaweedfs"]["command"]
    assert "-s3.config=/config/s3.json" in command
    assert "-dir=/data" in command


def test_workload_environment_carries_proxy_settings():
    env = core.plan_workload(PROXY).layer["services"]["seaweedfs"]["environment"]
    assert (env["https_proxy"], env["http_proxy"], env["no_proxy"]) == (
        "https://proxy:1",
        "http://proxy:2",
        "a,b",
    )


def test_workload_restarts_when_the_config_changes():
    # The config hash is in the service environment, so a new config means a new layer.
    plan = core.plan_workload(PROXY)
    env = plan.layer["services"]["seaweedfs"]["environment"]
    assert env["_config_hash"] == hashlib.sha512(plan.config_text.encode()).hexdigest()


def test_workload_check_fails_on_the_first_failure():
    # threshold=1: otherwise a short outage never fires `check-failed`, and so never
    # `check-recovered`.
    check = core.plan_workload(PROXY).layer["checks"]["s3-online"]
    assert check["threshold"] == 1
    assert check["http"]["url"] == "http://localhost:8333"


def test_workload_plan_is_deterministic():
    assert core.plan_workload(PROXY) == core.plan_workload(PROXY)


# --- Workload version ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, number",
    [
        ("version 30GB 3.97 76452ab59 linux amd64", "3.97"),
        ("version 30GB 3.97.1 76452ab59 linux amd64", "3.97.1"),
        ("version 3.97", "3.97"),
    ],
)
def test_version_is_extracted(text, number):
    assert core.parse_workload_version(core.VersionOutput(text)) == core.KnownVersion(number)


@pytest.mark.parametrize("text", ["", "garbage", "version", "version abc"])
def test_unparsable_output_gives_unknown_version(text):
    assert core.parse_workload_version(core.VersionOutput(text)) == core.UnknownVersion()


def test_unavailable_probe_gives_unknown_version():
    assert core.parse_workload_version(core.VersionUnavailable()) == core.UnknownVersion()


def test_version_labels():
    assert core.KnownVersion("3.97").label == "3.97"
    assert core.UnknownVersion().label == ""


# --- Bucket plan ---------------------------------------------------------------------------


def make_facts(**overrides):
    facts = {
        "is_leader": True,
        "pebble_reachable": True,
        "config_bucket": "default-bucket",
        "relations": (),
        "endpoint_host": "swfs-0.svc",
    }
    facts.update(overrides)
    return core.BucketFacts(**facts)


def relation(id, active=True):
    return core.RelationFact(id=id, name="s3-credentials", active=active)


def test_non_leader_plans_nothing():
    assert core.plan_buckets(make_facts(is_leader=False, relations=(relation(1),))) == ()


def test_unreachable_pebble_plans_nothing():
    assert core.plan_buckets(make_facts(pebble_reachable=False, relations=(relation(1),))) == ()


def test_config_bucket_is_always_planned_first():
    requests = core.plan_buckets(make_facts(relations=(relation(7),)))
    assert requests[0] == core.ConfigBucket("default-bucket")


def test_each_active_relation_gets_a_bucket_named_after_it():
    requests = core.plan_buckets(make_facts(relations=(relation(3), relation(8))))
    assert [r.name for r in requests] == [
        "default-bucket",
        "s3-credentials-3",
        "s3-credentials-8",
    ]


def test_departing_relations_are_skipped():
    requests = core.plan_buckets(make_facts(relations=(relation(1), relation(2, active=False))))
    assert [r.name for r in requests] == ["default-bucket", "s3-credentials-1"]


def test_relation_data_contract():
    (_, request) = core.plan_buckets(make_facts(relations=(relation(4),)))
    assert isinstance(request, core.RelationBucket)
    assert request.relation_id == 4
    assert dict(request.data) == {
        "endpoint": "http://swfs-0.svc:8333",
        "access-key": "placeholder",
        "secret-key": "placeholder",
        "bucket": "s3-credentials-4",
    }


def test_relation_data_is_sorted():
    (_, request) = core.plan_buckets(make_facts(relations=(relation(4),)))
    keys = [key for key, _ in request.data]
    assert keys == sorted(keys)


# --- Judging a bucket attempt --------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 201, 204, 299, 409])
def test_bucket_exists_after_success_or_conflict(status):
    attempt = core.Attempt(core.ConfigBucket("b"), core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.BucketReady()


@pytest.mark.parametrize("status", [199, 300, 301, 400, 403, 404, 500, 503])
def test_other_statuses_fail_with_the_status_in_the_reason(status):
    attempt = core.Attempt(core.ConfigBucket("b"), core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.BucketFailed(
        f"Cannot create bucket 'b': HTTP {status}"
    )


def test_no_reply_fails_with_the_cause():
    attempt = core.Attempt(core.ConfigBucket("b"), core.NoReply("refused"))
    assert core.judge_bucket(attempt) == core.BucketFailed("S3 endpoint unreachable: refused")


# --- Settling a batch of attempts ----------------------------------------------------------


def relation_bucket(id):
    name = f"s3-credentials-{id}"
    return core.RelationBucket(name, id, (("bucket", name),))


def test_settle_nothing():
    assert core.settle(()) == core.Settlement(publications=(), failures=())


def test_settle_publishes_relation_data_for_each_bucket_that_exists():
    one, two = relation_bucket(1), relation_bucket(2)
    settlement = core.settle(
        (
            core.Attempt(core.ConfigBucket("b"), core.HttpReply(200)),
            core.Attempt(one, core.HttpReply(200)),
            core.Attempt(two, core.HttpReply(409)),
        )
    )
    assert settlement.publications == (
        core.Publication(1, one.data),
        core.Publication(2, two.data),
    )
    assert settlement.failures == ()


def test_settle_does_not_publish_for_a_bucket_that_failed():
    one, two = relation_bucket(1), relation_bucket(2)
    settlement = core.settle(
        (
            core.Attempt(one, core.NoReply("refused")),
            core.Attempt(two, core.HttpReply(200)),
        )
    )
    assert settlement.publications == (core.Publication(2, two.data),)


def test_settle_reports_each_distinct_failure_once_sorted():
    settlement = core.settle(
        (
            core.Attempt(core.ConfigBucket("b"), core.NoReply("refused")),
            core.Attempt(relation_bucket(1), core.NoReply("refused")),
            core.Attempt(relation_bucket(2), core.HttpReply(500)),
        )
    )
    assert settlement.failures == (
        "Cannot create bucket 's3-credentials-2': HTTP 500",
        "S3 endpoint unreachable: refused",
    )


# --- Unit state ----------------------------------------------------------------------------


def test_no_pebble_beats_bucket_failures():
    assert core.unit_state(False, ("boom",)) == core.WaitingForPebble()


def test_bucket_failures_are_reported():
    state = core.unit_state(True, ("a", "b"))
    assert state == core.BucketsFailing(("a", "b"))
    assert state.message == "a; b"


def test_healthy_when_pebble_is_up_and_nothing_failed():
    assert core.unit_state(True, ()) == core.Healthy()


def test_state_messages():
    assert core.WaitingForPebble().message == "Waiting for Pebble"
    assert core.Healthy().message == ""


# --- pebble-ready verdict ------------------------------------------------------------------


def test_pebble_ready_is_done_without_failures():
    assert core.pebble_ready_verdict(()) == core.Done()


def test_pebble_ready_asks_for_a_retry_with_the_reasons():
    assert core.pebble_ready_verdict(("a", "b")) == core.RetryHook("Provisioning failed: a; b")
