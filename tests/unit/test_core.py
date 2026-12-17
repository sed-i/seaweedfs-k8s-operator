# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Tests of the functional core (src/core.py): plain input -> output, no mocks, no `ops` runtime.

import hashlib
import json
import re

import pytest
from ops.pebble import Layer

import core
from config import Config

PROXY = core.ProxyEnv(https="https://proxy:1", http="http://proxy:2", no_proxy="a,b")
CONFIG_TEXT = Config().build()
DOMAIN = "seaweedfs-k8s-endpoints.m.svc.cluster.local"
MASTER = core.topology(f"seaweedfs-k8s-0.{DOMAIN}", "seaweedfs-k8s")
MEMBER = core.topology(f"seaweedfs-k8s-2.{DOMAIN}", "seaweedfs-k8s")


def layer_of(plan):
    return json.loads(plan.layer_json)


# --- Gate ----------------------------------------------------------------------------------


def unit(leader=True, pebble=True, planned_units=1, copies=1):
    return core.UnitFacts(
        leadership=core.Leader() if leader else core.NotLeader(),
        pebble=core.Connected() if pebble else core.WaitingForPebble(),
        planned_units=planned_units,
        copies=copies,
    )


def test_the_leader_with_pebble_is_ready_and_owns_the_buckets():
    assert core.gate(unit()) == core.Ready(owns_buckets=True)


def test_a_non_leader_with_pebble_is_ready_but_owns_no_buckets():
    assert core.gate(unit(leader=False)) == core.Ready(owns_buckets=False)


@pytest.mark.parametrize("leader", [True, False])
def test_a_missing_pebble_is_gated(leader):
    assert core.gate(unit(leader=leader, pebble=False)) == core.WaitingForPebble()


# --- Hook routing --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hook",
    [
        "leader-elected",
        "upgrade-charm",
        "config-changed",
        "seaweedfs-pebble-ready",
    ],
)
def test_hooks_that_may_change_the_workload_reconcile_everything(hook):
    assert core.action_for_hook(hook) == core.ReconcileAll()


@pytest.mark.parametrize(
    "hook",
    [
        "update-status",
        "seaweedfs-pebble-check-failed",
        "seaweedfs-pebble-check-recovered",
        "s3-credentials-relation-created",
        "s3-credentials-relation-changed",
        "s3-credentials-relation-broken",
        "cluster-relation-joined",
        "cluster-relation-departed",
    ],
)
def test_hooks_that_may_change_the_buckets_reconcile_them(hook):
    assert core.action_for_hook(hook) == core.ReconcileBuckets()


def test_detaching_the_storage_starts_the_departure():
    assert core.action_for_hook("data-storage-detaching") == core.Depart()


@pytest.mark.parametrize("hook", ["", "install", "start", "stop", "unknown-hook"])
def test_hooks_that_change_nothing_are_ignored(hook):
    assert core.action_for_hook(hook) == core.IgnoreHook()


# --- Topology ------------------------------------------------------------------------------


def test_the_master_is_on_pod_0_whichever_unit_asks():
    assert MASTER.is_master
    assert not MEMBER.is_master
    assert MASTER.master_host == MEMBER.master_host == f"seaweedfs-k8s-0.{DOMAIN}"


def test_a_unit_is_on_the_pod_of_its_ordinal():
    assert MEMBER.ordinal == 2
    assert MEMBER.host == f"seaweedfs-k8s-2.{DOMAIN}"
    assert MEMBER.pod_host(7) == f"seaweedfs-k8s-7.{DOMAIN}"


def test_an_app_name_that_ends_in_a_digit_does_not_confuse_the_ordinal():
    unit = core.topology("s3-2-10.s3-2-endpoints.m.svc.cluster.local", "s3-2")
    assert unit.ordinal == 10
    assert unit.master_host == "s3-2-0.s3-2-endpoints.m.svc.cluster.local"


# --- Copies --------------------------------------------------------------------------------


def test_the_copies_fit_when_there_are_enough_units():
    assert core.check_copies(1, 1) == core.CopiesOk()
    assert core.check_copies(3, 5) == core.CopiesOk()


def test_more_copies_than_planned_units_cannot_be_kept():
    state = core.check_copies(2, 1)
    assert state == core.TooFewUnits(2, 1)
    assert isinstance(state, core.TooFewUnits)
    assert state.message == (
        "copies=2 needs 2 units, the application is planned for 1: "
        "writes may fail until the units join"
    )


@pytest.mark.parametrize("copies, units", [(0, 3), (4, 5), (-1, 1)])
def test_copies_out_of_range_are_invalid_whatever_the_units(copies, units):
    state = core.check_copies(copies, units)
    assert state == core.InvalidCopies(copies)
    assert isinstance(state, core.InvalidCopies)
    assert state.message == f"Invalid copies {copies}: use 1, 2 or 3"


@pytest.mark.parametrize("copies, replication", [(1, "000"), (2, "001"), (3, "002")])
def test_each_copy_is_on_another_server_of_the_one_rack(copies, replication):
    assert core.replication(copies) == replication


# --- Workload plan -------------------------------------------------------------------------


def workload_of(topology=MASTER, copies=1) -> core.WorkloadPlan:
    plan = core.plan_workload(PROXY, topology, copies, CONFIG_TEXT)
    assert isinstance(plan, core.WorkloadPlan)
    return plan


def test_workload_layer_is_a_valid_pebble_layer():
    layer = Layer(workload_of().layer_json)
    assert list(layer.services) == ["seaweedfs"]
    assert list(layer.checks) == ["s3-online"]


def test_workload_layer_is_deep_sorted():
    # The same layer must always give the same text, or pebble restarts the workload.
    text = workload_of().layer_json
    assert text == json.dumps(json.loads(text), sort_keys=True)


def test_workload_command_uses_the_config_and_storage_paths():
    command = layer_of(workload_of())["services"]["seaweedfs"]["command"]
    assert "-s3.config=/config/s3.json" in command
    assert "-dir=/data" in command


def command_of(topology, copies=1):
    return layer_of(workload_of(topology, copies))["services"]["seaweedfs"]["command"]


def env_of(topology, copies=1):
    return layer_of(workload_of(topology, copies))["services"]["seaweedfs"]["environment"]


def test_the_master_runs_the_master_volume_server_filer_and_s3():
    assert command_of(MASTER) == (
        "/usr/bin/weed server -filer -filer.maxMB=64 -dir=/data -s3 -s3.config=/config/s3.json "
        f"-ip=seaweedfs-k8s-0.{DOMAIN} -ip.bind=0.0.0.0 -master.defaultReplication=000 "
        "-master.electionTimeout 1s -master.volumeSizeLimitMB=1024 -volume.max=10000"
    )


def test_the_other_units_run_without_a_master_and_report_to_the_one_on_pod_0():
    assert command_of(MEMBER) == (
        "/usr/bin/weed server -filer -filer.maxMB=64 -dir=/data -s3 -s3.config=/config/s3.json "
        f"-ip=seaweedfs-k8s-2.{DOMAIN} -ip.bind=0.0.0.0 -master=false "
        f"-master.peers=seaweedfs-k8s-0.{DOMAIN}:9333 -volume.max=10000"
    )


def test_the_master_keeps_as_many_copies_as_asked_and_repairs_them():
    assert "-master.defaultReplication=001" in command_of(MASTER, 2).split()
    assert env_of(MASTER, 2)["WEED_MASTER_MAINTENANCE_SCRIPTS"] == (
        "lock;volume.configure.replication -replication=001;volume.fix.replication -apply;unlock"
    )


def test_the_other_units_do_not_depend_on_the_copies():
    # So that a change of the copies restarts the master alone, and a typo restarts nothing.
    assert workload_of(MEMBER, 1) == workload_of(MEMBER, 3) == workload_of(MEMBER, 0)
    assert "WEED_MASTER_MAINTENANCE_SCRIPTS" not in env_of(MEMBER)


@pytest.mark.parametrize("copies", [0, 4])
def test_the_master_keeps_the_workload_for_an_invalid_copies(copies):
    assert core.plan_workload(PROXY, MASTER, copies, CONFIG_TEXT) == core.KeepWorkload(copies)


def test_workload_environment_carries_proxy_settings():
    env = layer_of(workload_of())["services"]["seaweedfs"]["environment"]
    assert (env["https_proxy"], env["http_proxy"], env["no_proxy"]) == (
        "https://proxy:1",
        "http://proxy:2",
        f"a,b,.{MASTER.domain}",
    )


def test_the_workload_no_proxy_adds_the_cluster_domain_without_model_entries():
    proxy = core.ProxyEnv(https="", http="", no_proxy="")
    plan = core.plan_workload(proxy, MASTER, 1, CONFIG_TEXT)
    env = layer_of(plan)["services"]["seaweedfs"]["environment"]
    assert env["no_proxy"] == f".{MASTER.domain}"


def test_the_workload_no_proxy_does_not_repeat_the_cluster_domain():
    proxy = core.ProxyEnv(https="", http="", no_proxy=f".{MASTER.domain},a")
    plan = core.plan_workload(proxy, MASTER, 1, CONFIG_TEXT)
    env = layer_of(plan)["services"]["seaweedfs"]["environment"]
    assert env["no_proxy"] == f".{MASTER.domain},a"


def test_workload_restarts_when_the_config_changes():
    # The config hash is in the service environment, so a new config means a new layer.
    plan = workload_of()
    env = layer_of(plan)["services"]["seaweedfs"]["environment"]
    assert env["_config_hash"] == hashlib.sha512(plan.config_text.encode()).hexdigest()


def test_workload_check_fails_on_the_first_failure():
    # threshold=1: otherwise a short outage never fires `check-failed`, and so never
    # `check-recovered`.
    check = layer_of(workload_of())["checks"]["s3-online"]
    assert check["threshold"] == 1
    assert check["http"]["url"] == "http://localhost:8333"


# --- Workload version ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "output, number",
    [
        ("version 30GB 3.97 76452ab59 linux amd64", "3.97"),
        ("version 30GB 3.97.1 76452ab59 linux amd64", "3.97.1"),
        ("version 3.97", "3.97"),
    ],
)
def test_version_is_extracted(output, number):
    version = core.parse_workload_version(output)
    assert version == core.KnownVersion(number)
    assert version.label == number


@pytest.mark.parametrize("output", ["", "garbage", "version", "version abc"])
def test_unparsable_output_gives_unknown_version(output):
    version = core.parse_workload_version(output)
    assert version == core.UnknownVersion()
    assert version.label == ""


# --- Bucket plan ---------------------------------------------------------------------------


def make_facts(**overrides):
    facts = {
        "config_bucket": None,
        "endpoint_host": "swfs-0.svc",
        "relations": (),
    }
    facts.update(overrides)
    return core.BucketFacts(**facts)


def relation(id, active=True, requested="", published=""):
    return core.RelationFact(
        id=id,
        name="s3-credentials",
        active=active,
        requested_bucket=requested,
        published_bucket=published,
    )


def names(plan):
    return [request.name for request in plan.requests]


def published(plan):
    return [(p.relation_id, p.credentials.bucket) for p in plan.publications]


def test_nothing_is_planned_without_a_config_bucket_or_a_relation():
    assert core.plan_buckets(make_facts()) == core.BucketPlan((), (), ())


def test_config_bucket_is_planned_first():
    plan = core.plan_buckets(make_facts(config_bucket="my-bucket", relations=(relation(7),)))
    assert names(plan) == ["my-bucket", "s3-credentials-7"]
    assert plan.invalid == ()


def test_each_active_relation_gets_a_bucket_named_after_it():
    plan = core.plan_buckets(make_facts(relations=(relation(3), relation(8))))
    assert names(plan) == ["s3-credentials-3", "s3-credentials-8"]
    assert published(plan) == [(3, "s3-credentials-3"), (8, "s3-credentials-8")]


def test_departing_relations_are_skipped():
    plan = core.plan_buckets(make_facts(relations=(relation(1), relation(2, active=False))))
    assert names(plan) == ["s3-credentials-1"]
    assert published(plan) == [(1, "s3-credentials-1")]


def test_the_bucket_a_requirer_asks_for_is_created_in_addition_and_published():
    plan = core.plan_buckets(make_facts(relations=(relation(5, requested="mimir-data"),)))
    assert names(plan) == ["s3-credentials-5", "mimir-data"]
    assert published(plan) == [(5, "mimir-data")]


def test_the_config_bucket_is_published_over_everything_else():
    plan = core.plan_buckets(
        make_facts(
            config_bucket="mine",
            relations=(relation(5, requested="mimir-data"), relation(6)),
        )
    )
    assert names(plan) == ["mine", "s3-credentials-5", "mimir-data", "s3-credentials-6"]
    assert published(plan) == [(5, "mine"), (6, "mine")]


def test_a_bucket_is_planned_once_however_many_ask_for_it():
    plan = core.plan_buckets(
        make_facts(
            config_bucket="shared",
            relations=(relation(1, requested="shared"), relation(2, requested="shared")),
        )
    )
    assert names(plan) == ["shared", "s3-credentials-1", "s3-credentials-2"]


def test_relation_data_contract():
    plan = core.plan_buckets(make_facts(relations=(relation(4),)))
    assert plan.publications == (
        core.Publication(
            4,
            core.S3Credentials(
                endpoint="http://swfs-0.svc:8333",
                access_key="placeholder",
                secret_key="placeholder",
                bucket="s3-credentials-4",
            ),
        ),
    )
    assert core.relation_data(plan.publications[0].credentials) == {
        "access-key": "placeholder",
        "bucket": "s3-credentials-4",
        "endpoint": "http://swfs-0.svc:8333",
        "secret-key": "placeholder",
    }


@pytest.mark.parametrize("name", ["default-bucket", "abc", "my.bucket-1", "a" * 63, "0a0"])
def test_valid_bucket_names_are_planned(name):
    config = core.plan_buckets(make_facts(config_bucket=name))
    assert config.requests == (core.BucketRequest(name),)
    assert config.invalid == ()

    requested = core.plan_buckets(make_facts(relations=(relation(1, requested=name),)))
    assert names(requested) == ["s3-credentials-1", name]
    assert requested.invalid == ()


INVALID_NAMES = [
    "",
    "ab",
    "a" * 64,
    "My-Bucket",
    "my bucket",
    "my_bucket",
    "a/b",
    "-abc",
    "abc-",
    ".abc",
    "a..b",
]


@pytest.mark.parametrize("name", INVALID_NAMES)
def test_invalid_config_bucket_names_are_not_planned(name):
    plan = core.plan_buckets(make_facts(config_bucket=name, relations=(relation(1),)))
    assert names(plan) == ["s3-credentials-1"]  # the relation buckets are not held back
    assert published(plan) == [(1, "s3-credentials-1")]
    assert plan.invalid == (core.InvalidName(name),)


@pytest.mark.parametrize("name", INVALID_NAMES[1:])  # an empty name is no request
def test_invalid_requested_bucket_names_are_not_planned(name):
    plan = core.plan_buckets(make_facts(relations=(relation(1, requested=name),)))
    assert names(plan) == ["s3-credentials-1"]
    assert published(plan) == [(1, "s3-credentials-1")]
    assert plan.invalid == (core.InvalidName(name),)


def test_an_invalid_requested_name_is_ignored_when_the_config_bucket_is_set():
    plan = core.plan_buckets(
        make_facts(config_bucket="mine", relations=(relation(1, requested="My Bucket"),))
    )

    assert published(plan) == [(1, "mine")]
    assert plan.invalid == ()
    assert plan.ignored == (core.IgnoredName(1, "My Bucket"),)
    assert "bucket config option is set and takes precedence" in plan.ignored[0].message
    assert "My Bucket" in plan.ignored[0].message


def test_invalid_name_says_what_is_wrong():
    message = core.InvalidName("my bucket").message
    assert message.startswith("Invalid bucket name 'my bucket': ")
    assert "lowercase" in message


# --- Judging a bucket attempt --------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 201, 204, 299, 409])
def test_bucket_exists_after_success_or_conflict(status):
    attempt = core.Attempt(core.BucketRequest("b"), core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.BucketReady()


@pytest.mark.parametrize("status", [500, 502, 503, 599])
def test_server_errors_may_heal(status):
    request = core.BucketRequest("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.ServerError(request, status)


@pytest.mark.parametrize("status", [199, 300, 301, 400, 403, 404])
def test_other_statuses_are_refusals(status):
    request = core.BucketRequest("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.Rejected(request, status)


@pytest.mark.parametrize("status", [408, 429])
def test_asking_to_try_again_later_may_heal(status):
    request = core.BucketRequest("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.ServerError(request, status)


def test_no_reply_is_unreachable_with_the_cause():
    request = core.BucketRequest("b")
    attempt = core.Attempt(request, core.NoReply("refused"))
    assert core.judge_bucket(attempt) == core.Unreachable(request, "refused")


def test_failures_say_what_went_wrong():
    request = core.BucketRequest("b")
    assert core.Unreachable(request, "refused").message == "S3 endpoint unreachable: refused"
    assert core.ServerError(request, 503).message == "Cannot create bucket 'b': HTTP 503"
    assert core.Rejected(request, 403).message == "Cannot create bucket 'b': HTTP 403"


# --- Settling a batch of attempts ----------------------------------------------------------


def plan_of(*requests, publications=(), invalid=(), config_bucket=None):
    return core.BucketPlan(
        requests=requests,
        publications=publications,
        invalid=invalid,
        config_bucket=config_bucket,
    )


def publication(id, bucket=None, previous=""):
    credentials = core.S3Credentials(
        endpoint="http://swfs-0.svc:8333",
        access_key="a",
        secret_key="s",
        bucket=bucket or f"s3-credentials-{id}",
    )
    return core.Publication(id, credentials, previous)


def request(name):
    return core.BucketRequest(name)


def test_settle_nothing():
    assert core.settle(plan_of(), ()) == core.Settlement(
        publications=(), failures=(), buckets=()
    )


def test_settle_publishes_each_relation_whose_bucket_exists():
    config, one, two = request("b"), request("s3-credentials-1"), request("s3-credentials-2")
    settlement = core.settle(
        plan_of(config, one, two, publications=(publication(1), publication(2))),
        (
            core.Attempt(config, core.HttpReply(200)),
            core.Attempt(one, core.HttpReply(200)),
            core.Attempt(two, core.HttpReply(409)),
        ),
    )
    assert settlement.publications == (publication(1), publication(2))
    assert settlement.buckets == ("b", "s3-credentials-1", "s3-credentials-2")
    assert settlement.failures == ()


def test_settle_publishes_the_bucket_a_relation_was_given_not_the_one_named_after_it():
    own, given = request("s3-credentials-1"), request("mine")
    settlement = core.settle(
        plan_of(own, given, publications=(publication(1, bucket="mine"),)),
        (
            core.Attempt(own, core.NoReply("refused")),
            core.Attempt(given, core.HttpReply(200)),
        ),
    )
    assert settlement.publications == (publication(1, bucket="mine"),)
    assert settlement.failures == (core.Unreachable(own, "refused"),)


def test_settle_does_not_publish_for_a_bucket_that_failed():
    one, two = request("s3-credentials-1"), request("s3-credentials-2")
    settlement = core.settle(
        plan_of(one, two, publications=(publication(1), publication(2))),
        (
            core.Attempt(one, core.NoReply("refused")),
            core.Attempt(two, core.HttpReply(200)),
        ),
    )
    assert settlement.publications == (publication(2),)
    assert settlement.buckets == ("s3-credentials-2",)
    assert settlement.failures == (core.Unreachable(one, "refused"),)
    assert settlement.in_effect == ""


def test_a_failed_config_bucket_says_the_previous_buckets_are_in_effect():
    new = request("new")
    settlement = core.settle(
        plan_of(
            new,
            publications=(publication(1, bucket="new", previous="old"),),
            config_bucket="new",
        ),
        (core.Attempt(new, core.HttpReply(403)),),
    )

    assert settlement.publications == ()
    assert settlement.in_effect == (
        "the config bucket 'new' is not in effect; "
        "the relations still use their previous buckets"
    )
    assert core.unit_state(unit(), settlement).message == (
        "Cannot create bucket 'new': HTTP 403; the config bucket 'new' is not in effect; "
        "the relations still use their previous buckets"
    )


def test_a_failed_requested_bucket_says_the_previous_buckets_are_in_effect():
    new = request("new")
    settlement = core.settle(
        plan_of(new, publications=(publication(1, bucket="new", previous="old"),)),
        (core.Attempt(new, core.HttpReply(503)),),
    )

    assert settlement.in_effect == "the relations still use their previous buckets"
    assert core.unit_state(unit(), settlement).message == (
        "Cannot create bucket 'new': HTTP 503; the relations still use their previous buckets"
    )


def test_settle_lets_a_later_attempt_replace_an_earlier_one():
    one, two = request("s3-credentials-1"), request("s3-credentials-2")
    settlement = core.settle(
        plan_of(one, two, publications=(publication(1), publication(2))),
        (
            core.Attempt(one, core.NoReply("refused")),
            core.Attempt(two, core.HttpReply(200)),
            core.Attempt(one, core.HttpReply(200)),  # the retry
        ),
    )
    assert settlement.publications == (publication(1), publication(2))
    assert settlement.failures == ()


def test_settle_reports_the_names_that_are_invalid():
    plan = plan_of(invalid=(core.InvalidName("a b"),))
    settlement = core.settle(plan, ())
    assert settlement.failures == (core.InvalidName("a b"),)


def test_settle_refuses_a_plan_that_was_not_attempted():
    # A request that was planned but never attempted is a bug of the caller: it must not pass
    # for a bucket that exists, nor vanish.
    with pytest.raises(KeyError):
        core.settle(plan_of(request("s3-credentials-1")), ())


def test_settle_unreachable_reports_every_request_and_publishes_nothing():
    one = request("s3-credentials-1")
    config = request("b")
    invalid = core.InvalidName("a b")
    plan = plan_of(config, one, publications=(publication(1),), invalid=(invalid,))
    settlement = core.settle_unreachable(plan, "refused")
    assert settlement.publications == ()
    assert settlement.buckets == ()
    assert settlement.failures == (
        invalid,
        core.Unreachable(config, "refused"),
        core.Unreachable(one, "refused"),
    )


# --- Retrying ------------------------------------------------------------------------------


def settlement_of(*failures):
    return core.Settlement(publications=(), failures=failures, buckets=())


def test_nothing_failed_nothing_to_retry():
    assert core.next_retry(settlement_of(), 0) == core.GiveUp()


def test_only_the_buckets_that_may_heal_are_retried():
    one, two, three = request("one"), request("two"), request("three")
    step = core.next_retry(
        settlement_of(
            core.Unreachable(one, "refused"),
            core.Rejected(two, 403),
            core.ServerError(three, 503),
            core.InvalidName("a b"),
        ),
        0,
    )
    assert step == core.RetryNow(requests=(one, three), number=1, delay=core.BUCKET_RETRY_DELAY)


def test_a_refusal_is_not_retried():
    failures = (core.Rejected(core.BucketRequest("b"), 403), core.InvalidName("a b"))
    assert core.next_retry(settlement_of(*failures), 0) == core.GiveUp()


def test_retries_are_numbered_and_limited():
    failure = core.Unreachable(core.BucketRequest("b"), "refused")
    numbers = []
    for done in range(core.BUCKET_RETRIES + 1):
        step = core.next_retry(settlement_of(failure), done)
        numbers.append(step.number if isinstance(step, core.RetryNow) else None)
    assert numbers == [1, 2, 3, None]


def test_retry_message_counts_the_retries():
    failure = core.Unreachable(core.BucketRequest("b"), "refused")
    step = core.next_retry(settlement_of(failure), 1)
    assert isinstance(step, core.RetryNow)
    assert step.message == "Retrying bucket creation (2/3)"


# --- Unit state ----------------------------------------------------------------------------

REFUSED = core.Unreachable(core.BucketRequest("b"), "refused")
FORBIDDEN = core.Rejected(core.BucketRequest("b"), 403)


def test_no_pebble_beats_bucket_failures():
    assert core.unit_state(unit(pebble=False), settlement_of(REFUSED)) == core.WaitingForPebble()


def test_an_unreachable_endpoint_is_waited_for():
    state = core.unit_state(unit(), settlement_of(REFUSED))
    assert state == core.WaitingForS3((REFUSED,))
    assert isinstance(state, core.WaitingForS3)
    assert state.message == "S3 endpoint unreachable: refused"


def test_a_refusal_needs_an_admin():
    state = core.unit_state(unit(), settlement_of(FORBIDDEN))
    assert state == core.BucketsRejected((FORBIDDEN,))
    assert isinstance(state, core.BucketsRejected)
    assert state.message == "Cannot create bucket 'b': HTTP 403"


def test_an_invalid_name_needs_an_admin():
    invalid = core.InvalidName("a b")
    assert core.unit_state(unit(), settlement_of(invalid)) == core.BucketsRejected((invalid,))


def test_a_refusal_beats_an_unreachable_endpoint():
    state = core.unit_state(unit(), settlement_of(REFUSED, FORBIDDEN))
    assert state == core.BucketsRejected((FORBIDDEN,))


def test_the_same_failure_is_reported_once_and_in_order():
    other = core.Unreachable(core.BucketRequest("c"), "refused")
    server = core.ServerError(core.BucketRequest("d"), 503)
    state = core.unit_state(unit(), settlement_of(server, REFUSED, other))
    assert isinstance(state, core.WaitingForS3)
    assert state.message == "Cannot create bucket 'd': HTTP 503; S3 endpoint unreachable: refused"


def test_healthy_when_pebble_is_up_and_nothing_failed():
    assert core.unit_state(unit(), settlement_of()) == core.Healthy()


def test_nothing_is_known_about_buckets_that_were_not_attempted():
    assert core.unit_state(unit(), core.NotAssessed()) == core.NotAssessed()


def test_missing_pebble_is_reported_even_when_buckets_were_not_attempted():
    assert core.unit_state(unit(pebble=False), core.NotAssessed()) == core.WaitingForPebble()


def test_a_non_leader_is_healthy_when_its_s3_endpoint_serves():
    assert core.unit_state(unit(leader=False), core.Serving()) == core.Healthy()


def test_a_non_leader_waits_for_its_s3_endpoint():
    state = core.unit_state(unit(leader=False), core.NotServing("refused"))
    assert state == core.NotServing("refused")
    assert isinstance(state, core.NotServing)
    assert state.message == "S3 endpoint unreachable: refused"


def test_a_2xx_or_3xx_reply_means_the_s3_endpoint_serves():
    assert core.judge_serving(core.HttpReply(200)) == core.Serving()
    assert core.judge_serving(core.HttpReply(302)) == core.Serving()


def test_an_http_error_reply_means_the_s3_endpoint_does_not_serve():
    state = core.judge_serving(core.HttpReply(503))
    assert state == core.NotServing("HTTP 503", unreachable=False)
    assert state.message == "S3 endpoint not serving: HTTP 503"


def test_an_unreachable_s3_endpoint_is_waited_for():
    state = core.judge_serving(core.NoReply("refused"))
    assert state == core.NotServing("refused")
    assert state.message == "S3 endpoint unreachable: refused"


def test_a_settled_endpoint_still_has_to_serve():
    settlement = settlement_of()

    assert core.after_settling(core.HttpReply(200), settlement) == settlement
    assert core.after_settling(core.HttpReply(500), settlement) == core.NotServing(
        "HTTP 500", unreachable=False
    )
    assert core.after_settling(core.NoReply("refused"), settlement) == core.NotServing(
        "refused"
    )


def test_bucket_failures_win_over_the_endpoint_status():
    settlement = settlement_of(FORBIDDEN)
    assert core.after_settling(core.HttpReply(500), settlement) == settlement


def test_a_failed_workload_is_the_ready_step_whatever_the_unit_owns():
    failure = core.WorkloadFailed("boom")

    assert core.ready_step(True, failure) == failure
    assert core.ready_step(False, failure) == failure


def test_a_unit_that_owns_the_buckets_attempts_them_after_the_workload_answers():
    answer = core.HttpReply(200)

    assert core.ready_step(True, answer) == core.AttemptBuckets(answer)


def test_a_unit_that_owns_no_buckets_only_judges_serving():
    answer = core.HttpReply(500)

    assert core.ready_step(False, answer) == core.JudgeServing(answer)


def test_a_failed_workload_is_reported_on_one_line():
    failure = core.WorkloadFailed("cannot perform the following tasks:\n- Start service")
    assert core.unit_state(unit(), failure) == failure
    assert failure.message == (
        "Workload failed to start: cannot perform the following tasks: - Start service"
    )


def test_a_workload_failure_tells_the_admin_to_reconcile():
    failure = core.workload_failure("boom")
    assert failure.reason == "boom (run reconcile to retry)"
    assert failure.message == "Workload failed to start: boom (run reconcile to retry)"


def test_a_failed_workload_comes_after_the_gate():
    failure = core.WorkloadFailed("boom")
    assert core.unit_state(unit(pebble=False), failure) == core.WaitingForPebble()


def test_a_stored_workload_failure_is_shown_until_a_reconcile_replaces_it():
    stored = "replan failed: - exited quickly (run reconcile to retry)"
    for outcome in (
        core.Serving(),
        core.NotServing("refused"),
        core.NotAssessed(),
        settlement_of(),
    ):
        state = core.unit_state(unit(), outcome, stored)
        assert state == core.WorkloadFailed(stored)
        assert state.message == (
            "Workload failed to start: replan failed: - exited quickly (run reconcile to retry)"
        )


def test_a_stored_workload_failure_comes_after_the_gate_and_the_copies_check():
    assert core.unit_state(unit(pebble=False), core.NotAssessed(), "boom") == (
        core.WaitingForPebble()
    )
    assert core.unit_state(unit(copies=2), core.NotAssessed(), "boom") == core.TooFewUnits(2, 1)


def test_a_fresh_workload_failure_wins_over_a_stored_one():
    fresh = core.WorkloadFailed("fresh")
    assert core.unit_state(unit(), fresh, "stored") == fresh


def test_more_copies_than_planned_units_blocks_the_unit_after_the_gate_and_a_failed_workload():
    assert core.unit_state(unit(copies=2), settlement_of()) == core.TooFewUnits(2, 1)
    failure = core.WorkloadFailed("boom")
    assert core.unit_state(unit(copies=2), failure) == failure
    assert core.unit_state(unit(copies=2, pebble=False), settlement_of()) == (
        core.WaitingForPebble()
    )


def test_an_invalid_copies_blocks_every_unit_whatever_the_outcome():
    for outcome in (settlement_of(), core.Serving(), core.NotAssessed()):
        state = core.unit_state(unit(leader=False, copies=0), outcome)
        assert state == core.InvalidCopies(0)


def test_a_fresh_failure_wins_over_invalid_copies_but_a_stored_one_does_not():
    failure = core.WorkloadFailed("boom")

    assert core.unit_state(unit(copies=0), failure) == failure
    assert core.unit_state(unit(copies=0), core.NotAssessed(), "stored") == core.InvalidCopies(0)


# --- Unit status ---------------------------------------------------------------------------


def test_an_admin_is_asked_to_act_with_blocked():
    for state in (
        core.WorkloadFailed("boom"),
        core.InvalidCopies(0),
        core.TooFewUnits(2, 1),
        core.BucketsRejected((FORBIDDEN,)),
    ):
        assert core.unit_status(state) == core.ShowBlocked(state.message)


def test_a_unit_that_may_heal_by_itself_is_waiting():
    for state in (
        core.WaitingForPebble(),
        core.WaitingForS3((REFUSED,)),
        core.NotServing("refused"),
    ):
        assert core.unit_status(state) == core.ShowWaiting(state.message)


def test_a_healthy_unit_is_active():
    assert core.unit_status(core.Healthy()) == core.ShowActive()


def test_the_status_is_kept_when_nothing_new_is_known():
    assert core.unit_status(core.NotAssessed()) == core.KeepStatus()


# --- Reconcile action ----------------------------------------------------------------------


def test_a_healthy_reconcile_reports_the_buckets_it_settled():
    settlement = core.Settlement(publications=(), failures=(), buckets=("a", "b"))

    assert core.action_result(core.Healthy(), settlement) == core.ReportBuckets(("a", "b"))


def test_a_healthy_reconcile_that_settled_nothing_reports_nothing():
    assert core.action_result(core.Healthy(), core.Serving()) == core.NothingToReport()
    assert core.action_result(core.NotAssessed(), core.NotAssessed()) == core.NothingToReport()


def test_a_failed_reconcile_action_reports_the_state_message():
    state = core.WorkloadFailed("boom")

    assert core.action_result(state, state) == core.FailAction(
        "Workload failed to start: boom"
    )


# --- Weed shell ----------------------------------------------------------------------------

SHELL_HEADER = "master: localhost:9333 filer: localhost:8888\n"


def test_shell_commands_run_in_one_session_against_the_servers_of_the_charm():
    request = core.plan_shell("lock\n  s3.bucket.list \n\n", MEMBER)

    assert request == core.ShellRequest(
        argv=(
            "/usr/bin/weed",
            "shell",
            f"-master=seaweedfs-k8s-0.{DOMAIN}:9333",
            "-filer=localhost:8888",
        ),
        stdin="lock\ns3.bucket.list\n",
        commands=2,
        timeout=60,
    )


@pytest.mark.parametrize("command", ["", "  \n\t\n"])
def test_a_blank_command_is_nothing_to_run(command):
    assert core.plan_shell(command, MEMBER) == core.NothingToRun()


def shell_output(command, stdout):
    request = core.plan_shell(command, MEMBER)
    return core.report_shell(request, core.ShellRan(SHELL_HEADER + stdout, "")).output


def test_the_header_and_the_prompts_are_stripped_from_the_output_of_one_command():
    output = shell_output("s3.bucket.list", "> default-bucket\ns3-credentials-2\n> ")

    assert output == "default-bucket\ns3-credentials-2"


def test_the_outputs_of_several_commands_do_not_run_together():
    output = shell_output("fs.cat /a\ns3.bucket.list", '> {"a": 1}> default-bucket size:0\n> ')

    assert output == '{"a": 1}\ndefault-bucket size:0'


def test_a_command_that_printed_nothing_leaves_nothing():
    assert shell_output("bogus\nfs.ls /buckets", "> > default-bucket\n> ") == "default-bucket"


def test_tabs_and_trailing_spaces_are_dropped_so_that_juju_prints_lines():
    output = shell_output(
        "s3.bucket.list",
        "> default-bucket\tsize:0\tchunk:0 \n  s3-credentials-2\tsize:208\tchunk:1\t\n> ",
    )

    first, second = output.splitlines()
    assert first.split() == ["default-bucket", "size:0", "chunk:0"]
    assert second.split() == ["s3-credentials-2", "size:208", "chunk:1"]
    assert "\t" not in output
    assert first == first.rstrip() and second == second.rstrip()
    assert second.startswith("  s3-credentials-2")


def test_the_indentation_of_the_first_line_is_kept():
    assert shell_output("s3.bucket.list", ">   default-bucket\n> ") == "  default-bucket"


def test_the_output_of_a_single_command_is_kept_whole_even_if_it_contains_a_prompt():
    assert shell_output("help", "> Type: help <command> > file\n> ") == (
        "Type: help <command> > file"
    )


def test_the_output_of_several_commands_is_kept_as_it_is_when_the_prompts_cannot_be_told_apart():
    # One of the commands printed a prompt of its own: there are more prompts than commands.
    output = shell_output("fs.cat /a\nfs.cat /b", "> a> b\n> c\n> ")

    assert output == "a> b\n> c"


def test_the_messages_are_what_the_commands_said_on_stderr_without_the_logging():
    stderr = (
        "I1130 08:16:12.522555 masterclient.go:230 master localhost:9333 redirected to leader\n"
        ".I1130 08:16:12.600000 masterclient.go:230 master localhost:9333 connected\n"
        ".unknown command: bogus\n"
    )
    request = core.plan_shell("bogus", MEMBER)

    report = core.report_shell(request, core.ShellRan(f"{SHELL_HEADER}> > ", stderr))

    assert report == core.ShellReport(output="", messages="unknown command: bogus")
    assert report.to_results() == {"output": "", "messages": "unknown command: bogus"}


def test_there_is_no_messages_result_without_messages():
    report = core.ShellReport(output="default-bucket", messages="")

    assert report.to_results() == {"output": "default-bucket"}


def test_a_failed_shell_is_reported_on_one_line():
    failure = core.ShellFailed("non-zero exit code 1\nstderr=boom")

    assert failure.message == "weed shell failed: non-zero exit code 1 stderr=boom"


# --- Departure -----------------------------------------------------------------------------

LEAVING = core.topology(f"seaweedfs-k8s-3.{DOMAIN}", "seaweedfs-k8s")
SHELL_ARGV = (
    "/usr/bin/weed",
    "shell",
    f"-master=seaweedfs-k8s-0.{DOMAIN}:9333",
    "-filer=localhost:8888",
)


def pod(n):
    return f"seaweedfs-k8s-{n}.{DOMAIN}"


def departing(remaining=2, pebble=True, volumes=True, ec_shards=False):
    storage = (
        core.StorageFiles(volumes=volumes, ec_shards=ec_shards)
        if pebble
        else core.UnknownStorage()
    )
    return core.DepartureFacts(remaining_units=remaining, storage=storage)


def test_nothing_is_moved_when_the_application_goes_away():
    facts = departing(remaining=0, pebble=False, volumes=True)
    assert core.plan_departure(facts, LEAVING) == core.NothingToEvacuate()


def test_the_departure_head_does_not_need_the_storage_for_cheap_outcomes():
    staying = core.topology(f"seaweedfs-k8s-1.{DOMAIN}", "seaweedfs-k8s")

    assert core.plan_departure_head(0, LEAVING, core.Connected()) == core.NothingToEvacuate()
    assert core.plan_departure_head(2, staying, core.Connected()) == core.UnitStays(1, 2)
    assert (
        core.plan_departure_head(2, LEAVING, core.WaitingForPebble())
        == core.WaitingForPebble()
    )


def test_the_departure_head_asks_for_the_storage_when_it_matters():
    assert core.plan_departure_head(2, LEAVING, core.Connected()) == core.NeedsStorage()


def test_a_unit_that_stays_is_not_a_departure():
    staying = core.topology(f"seaweedfs-k8s-1.{DOMAIN}", "seaweedfs-k8s")

    plan = core.plan_departure(departing(remaining=2), staying)

    assert plan == core.UnitStays(1, 2)
    assert "not one of the highest units" in plan.message


def test_the_first_unit_above_the_planned_count_is_a_departure():
    leaving = core.topology(f"seaweedfs-k8s-2.{DOMAIN}", "seaweedfs-k8s")

    assert isinstance(core.plan_departure(departing(remaining=2), leaving), core.Evacuate)


def test_a_departing_unit_waits_for_pebble():
    facts = departing(pebble=False, volumes=False)
    assert core.plan_departure(facts, LEAVING) == core.WaitingForPebble()


def test_a_departing_unit_without_volumes_only_leaves():
    assert core.plan_departure(departing(volumes=False), LEAVING) == core.plan_leave(LEAVING)


def test_a_departing_unit_with_only_ec_shards_evacuates():
    plan = core.plan_departure(departing(volumes=False, ec_shards=True), LEAVING)
    assert isinstance(plan, core.Evacuate)


def test_leaving_is_a_session_of_its_own():
    me = f"{pod(3)}:8080"
    assert core.plan_leave(LEAVING) == core.Leave(
        core.ShellRequest(
            SHELL_ARGV,
            f"lock\nvolumeServer.state -nodes {me} -maintenanceOn\n"
            f"volumeServer.leave -node {me} -apply\nunlock\n",
            commands=4,
            timeout=60,
        )
    )


def test_a_departing_unit_moves_its_volumes_to_each_unit_that_stays_in_turn():
    me = f"{pod(3)}:8080"
    evacuate = "volumeServer.evacuate -node {me} -target {target}:8080 -skipNonMoveable -apply\n"
    assert core.plan_departure(departing(remaining=2), LEAVING) == core.Evacuate(
        core.ShellRequest(
            SHELL_ARGV,
            f"lock\nvolumeServer.state -nodes {me} -maintenanceOn\n"
            + evacuate.format(me=me, target=pod(1))
            + evacuate.format(me=me, target=pod(0))
            + "unlock\n",
            commands=5,
            timeout=3600,
        ),
        remaining_units=2,
    )


def test_units_that_leave_together_start_on_different_units_that_stay():
    leaving = core.topology(f"seaweedfs-k8s-4.{DOMAIN}", "seaweedfs-k8s")
    plan = core.plan_departure(departing(remaining=3), leaving)
    assert isinstance(plan, core.Evacuate)
    assert re.findall(r"-target (\S+):8080", plan.request.stdin) == [pod(1), pod(2), pod(0)]


def test_the_evacuation_says_what_it_does_and_why_it_failed():
    plan = core.plan_departure(departing(), LEAVING)
    assert isinstance(plan, core.Evacuate)
    assert plan.message == "Evacuating volumes to the units that stay"
    failed = core.SessionFailed("error: boom")
    assert plan.failure(failed) == "Volume evacuation failed: error: boom"
    assert core.plan_leave(LEAVING).failure(failed) == "Leaving the cluster failed: error: boom"


def test_no_ec_shard_left_is_nothing_to_report():
    files = core.StorageFiles(volumes=True, ec_shards=False)

    assert core.judge_ec_shards(files) == core.NoEcShards()


def test_ec_shards_left_behind_say_what_to_do():
    files = core.StorageFiles(volumes=False, ec_shards=True)

    remain = core.judge_ec_shards(files)

    assert remain == core.EcShardsRemain()
    assert remain.message == "Volume evacuation failed: EC shards remain on the unit"
    assert "ec.balance -apply" in remain.hint
    assert "ec.shard.unmount" in remain.hint


def test_the_copies_are_checked_by_listing_the_volumes():
    assert core.plan_copies_check(LEAVING) == core.ShellRequest(
        SHELL_ARGV, "volume.list\n", commands=1, timeout=60
    )


def test_a_session_that_only_logged_went_through():
    stderr = (
        "I1130 08:16:12.522555 masterclient.go:230 master x redirected to leader\n"
        ".I1130 08:16:12.600000 masterclient.go:230 master x connected\n"
        "..\n"
    )
    assert core.judge_session(core.ShellRan(f"{SHELL_HEADER}> > ", stderr)) == core.SessionDone()


def test_a_command_that_failed_fails_the_session():
    ran = core.ShellRan("", ".error: boom\n.unknown command: bogus\n")
    assert core.judge_session(ran) == core.SessionFailed("error: boom; unknown command: bogus")


def test_a_session_that_could_not_run_fails_on_one_line():
    failed = core.ShellFailed("non-zero exit code 1\nx")
    assert core.judge_session(failed) == core.SessionFailed("non-zero exit code 1 x")


def volume_list(volumes_by_pod):
    """Return what `volume.list` prints when each pod holds the volumes of these ids."""
    lines = [
        "Topology volumeSizeLimit:1024 MB hdd(volume:3/20000 active:3 free:19997 remote:0)",
        "  DataCenter DefaultDataCenter hdd(volume:3/20000 active:3 free:19997 remote:0)",
        "    Rack DefaultRack hdd(volume:3/20000 active:3 free:19997 remote:0)",
    ]
    for n, ids in volumes_by_pod.items():
        lines.append(f"      DataNode {pod(n)}:8080 hdd(volume:{len(ids)}/10000 active:0)")
        lines.append("        Disk hdd(volume:1/10000 active:0 free:9999 remote:0)")
        lines += [
            f"          volume Id:{i}, Size:8, ReplicaPlacement:001, Collection:c, Version:3"
            for i in ids
        ]
    return f"{SHELL_HEADER}> " + "\n".join(lines) + "\n> "


def copies_of(volumes_by_pod, remaining=2):
    outcome = core.ShellRan(volume_list(volumes_by_pod), "")
    return core.judge_copies(outcome, LEAVING, remaining)


def test_every_volume_left_is_fine_when_the_units_that_stay_hold_a_copy_of_each():
    assert copies_of({3: (1, 2), 0: (1, 2)}) == core.AllCopied()
    assert copies_of({3: (1, 2), 0: (1,), 1: (2,)}) == core.AllCopied()


def test_a_unit_that_holds_no_volume_has_nothing_stranded():
    assert copies_of({3: (), 0: (1,)}) == core.AllCopied()


def test_volumes_only_on_units_that_leave_are_stranded():
    # Pod 4 leaves too: its copy is no copy to count on.
    stranded = copies_of({3: (7, 1, 3), 4: (3, 7), 0: (1,)})
    assert stranded == core.Stranded((3, 7))
    assert isinstance(stranded, core.Stranded)
    assert stranded.message == (
        "Volume evacuation failed: no unit that stays has a copy of volume 3, 7"
    )


def test_a_unit_the_cluster_does_not_list_is_not_known_to_hold_nothing():
    unlisted = copies_of({0: (1,), 1: (2,)})
    assert unlisted == core.Unlisted()
    assert isinstance(unlisted, core.Unlisted)
    assert unlisted.message == (
        "Volume evacuation failed: the volume server of this unit is not in the cluster"
    )


def test_the_copies_check_fails_with_the_session():
    assert core.judge_copies(core.ShellFailed("boom\nx"), LEAVING, 2) == core.SessionFailed(
        "boom x"
    )
    ran = core.ShellRan(volume_list({3: (1,), 0: (1,)}), ".error: boom\n")
    assert core.judge_copies(ran, LEAVING, 2) == core.SessionFailed("error: boom")
