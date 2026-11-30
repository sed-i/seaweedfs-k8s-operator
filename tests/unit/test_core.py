# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Tests of the functional core (src/core.py): plain input -> output, no mocks, no `ops` runtime.

import hashlib
import json

import pytest
from ops.pebble import Layer

import core

PROXY = core.ProxyEnv(https="https://proxy:1", http="http://proxy:2", no_proxy="a,b")


def layer_of(plan):
    return json.loads(plan.layer_json)


# --- Gate ----------------------------------------------------------------------------------


def unit(leader=True, pebble=True, planned_units=1):
    return core.UnitFacts(
        leadership=core.Leader() if leader else core.NotLeader(),
        pebble=core.Connected() if pebble else core.WaitingForPebble(),
        planned_units=planned_units,
    )


def test_a_lone_leader_with_pebble_is_ready():
    assert core.gate(unit()) == core.Ready()


def test_a_non_leader_is_gated():
    assert core.gate(unit(leader=False)) == core.NotLeader()


def test_a_missing_pebble_is_gated():
    assert core.gate(unit(pebble=False)) == core.WaitingForPebble()


def test_a_non_leader_is_gated_before_missing_pebble():
    assert core.gate(unit(leader=False, pebble=False)) == core.NotLeader()


@pytest.mark.parametrize("leader", [True, False])
@pytest.mark.parametrize("pebble", [True, False])
def test_every_unit_of_a_scaled_out_application_is_gated(leader, pebble):
    assert core.gate(unit(leader, pebble, planned_units=2)) == core.ScaledOut()


def test_scaled_out_message_says_what_to_do():
    assert core.ScaledOut().message == "Scaling not supported: scale to 1 unit"


# --- Workload plan -------------------------------------------------------------------------


def test_workload_layer_is_a_valid_pebble_layer():
    layer = Layer(core.plan_workload(PROXY).layer_json)
    assert list(layer.services) == ["seaweedfs"]
    assert list(layer.checks) == ["s3-online"]


def test_workload_layer_is_deep_sorted():
    # The same layer must always give the same text, or pebble restarts the workload.
    text = core.plan_workload(PROXY).layer_json
    assert text == json.dumps(json.loads(text), sort_keys=True)


def test_workload_command_uses_the_config_and_storage_paths():
    command = layer_of(core.plan_workload(PROXY))["services"]["seaweedfs"]["command"]
    assert "-s3.config=/config/s3.json" in command
    assert "-dir=/data" in command


def test_workload_environment_carries_proxy_settings():
    env = layer_of(core.plan_workload(PROXY))["services"]["seaweedfs"]["environment"]
    assert (env["https_proxy"], env["http_proxy"], env["no_proxy"]) == (
        "https://proxy:1",
        "http://proxy:2",
        "a,b",
    )


def test_workload_restarts_when_the_config_changes():
    # The config hash is in the service environment, so a new config means a new layer.
    plan = core.plan_workload(PROXY)
    env = layer_of(plan)["services"]["seaweedfs"]["environment"]
    assert env["_config_hash"] == hashlib.sha512(plan.config_text.encode()).hexdigest()


def test_workload_check_fails_on_the_first_failure():
    # threshold=1: otherwise a short outage never fires `check-failed`, and so never
    # `check-recovered`.
    check = layer_of(core.plan_workload(PROXY))["checks"]["s3-online"]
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
        "config_bucket": "default-bucket",
        "endpoint_host": "swfs-0.svc",
        "relations": (),
    }
    facts.update(overrides)
    return core.BucketFacts(**facts)


def relation(id, active=True):
    return core.RelationFact(id=id, name="s3-credentials", active=active)


def names(plan):
    return [request.name for request in plan.requests]


def test_config_bucket_is_always_planned_first():
    plan = core.plan_buckets(make_facts(relations=(relation(7),)))
    assert plan.requests[0] == core.ConfigBucket("default-bucket")
    assert plan.invalid == ()


def test_each_active_relation_gets_a_bucket_named_after_it():
    plan = core.plan_buckets(make_facts(relations=(relation(3), relation(8))))
    assert names(plan) == ["default-bucket", "s3-credentials-3", "s3-credentials-8"]


def test_departing_relations_are_skipped():
    plan = core.plan_buckets(make_facts(relations=(relation(1), relation(2, active=False))))
    assert names(plan) == ["default-bucket", "s3-credentials-1"]


def test_relation_data_contract():
    plan = core.plan_buckets(make_facts(relations=(relation(4),)))
    request = plan.requests[1]
    assert isinstance(request, core.RelationBucket)
    assert request.relation_id == 4
    assert request.credentials.to_databag() == {
        "endpoint": "http://swfs-0.svc:8333",
        "access-key": "placeholder",
        "secret-key": "placeholder",
        "bucket": "s3-credentials-4",
    }


def test_relation_data_keys_are_sorted():
    request = core.plan_buckets(make_facts(relations=(relation(4),))).requests[1]
    assert isinstance(request, core.RelationBucket)
    keys = list(request.credentials.to_databag())
    assert keys == sorted(keys)


@pytest.mark.parametrize("name", ["default-bucket", "abc", "my.bucket-1", "a" * 63, "0a0"])
def test_valid_config_bucket_names_are_planned(name):
    plan = core.plan_buckets(make_facts(config_bucket=name))
    assert plan.requests == (core.ConfigBucket(name),)
    assert plan.invalid == ()


@pytest.mark.parametrize(
    "name",
    [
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
    ],
)
def test_invalid_config_bucket_names_are_not_planned(name):
    plan = core.plan_buckets(make_facts(config_bucket=name, relations=(relation(1),)))
    assert names(plan) == ["s3-credentials-1"]  # the relation buckets are not held back
    assert plan.invalid == (core.InvalidName(name),)


def test_invalid_name_says_what_is_wrong():
    message = core.InvalidName("my bucket").message
    assert message.startswith("Invalid bucket name 'my bucket': ")
    assert "lowercase" in message


# --- Judging a bucket attempt --------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 201, 204, 299, 409])
def test_bucket_exists_after_success_or_conflict(status):
    attempt = core.Attempt(core.ConfigBucket("b"), core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.BucketReady()


@pytest.mark.parametrize("status", [500, 502, 503, 599])
def test_server_errors_may_heal(status):
    request = core.ConfigBucket("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.ServerError(request, status)


@pytest.mark.parametrize("status", [199, 300, 301, 400, 403, 404])
def test_other_statuses_are_refusals(status):
    request = core.ConfigBucket("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.Rejected(request, status)


@pytest.mark.parametrize("status", [408, 429])
def test_asking_to_try_again_later_may_heal(status):
    request = core.ConfigBucket("b")
    attempt = core.Attempt(request, core.HttpReply(status))
    assert core.judge_bucket(attempt) == core.ServerError(request, status)


def test_no_reply_is_unreachable_with_the_cause():
    request = core.ConfigBucket("b")
    attempt = core.Attempt(request, core.NoReply("refused"))
    assert core.judge_bucket(attempt) == core.Unreachable(request, "refused")


def test_failures_say_what_went_wrong():
    request = core.ConfigBucket("b")
    assert core.Unreachable(request, "refused").message == "S3 endpoint unreachable: refused"
    assert core.ServerError(request, 503).message == "Cannot create bucket 'b': HTTP 503"
    assert core.Rejected(request, 403).message == "Cannot create bucket 'b': HTTP 403"


# --- Settling a batch of attempts ----------------------------------------------------------


def plan_of(*requests, invalid=()):
    return core.BucketPlan(requests=requests, invalid=invalid)


def relation_bucket(id):
    credentials = core.S3Credentials(
        endpoint="http://swfs-0.svc:8333",
        access_key="a",
        secret_key="s",
        bucket=f"s3-credentials-{id}",
    )
    return core.RelationBucket(id, credentials)


def test_settle_nothing():
    assert core.settle(plan_of(), ()) == core.Settlement(publications=(), failures=())


def test_settle_publishes_each_relation_bucket_that_exists():
    config, one, two = core.ConfigBucket("b"), relation_bucket(1), relation_bucket(2)
    settlement = core.settle(
        plan_of(config, one, two),
        (
            core.Attempt(config, core.HttpReply(200)),
            core.Attempt(one, core.HttpReply(200)),
            core.Attempt(two, core.HttpReply(409)),
        ),
    )
    assert settlement.publications == (one, two)
    assert settlement.failures == ()


def test_settle_does_not_publish_for_a_bucket_that_failed():
    one, two = relation_bucket(1), relation_bucket(2)
    settlement = core.settle(
        plan_of(one, two),
        (
            core.Attempt(one, core.NoReply("refused")),
            core.Attempt(two, core.HttpReply(200)),
        ),
    )
    assert settlement.publications == (two,)
    assert settlement.failures == (core.Unreachable(one, "refused"),)


def test_settle_lets_a_later_attempt_replace_an_earlier_one():
    one, two = relation_bucket(1), relation_bucket(2)
    settlement = core.settle(
        plan_of(one, two),
        (
            core.Attempt(one, core.NoReply("refused")),
            core.Attempt(two, core.HttpReply(200)),
            core.Attempt(one, core.HttpReply(200)),  # the retry
        ),
    )
    assert settlement.publications == (one, two)
    assert settlement.failures == ()


def test_settle_reports_the_names_that_are_invalid():
    plan = plan_of(invalid=(core.InvalidName("a b"),))
    settlement = core.settle(plan, ())
    assert settlement.failures == (core.InvalidName("a b"),)


def test_settle_refuses_a_plan_that_was_not_attempted():
    # A request that was planned but never attempted is a bug of the caller: it must not pass
    # for a bucket that exists, nor vanish.
    with pytest.raises(KeyError):
        core.settle(plan_of(relation_bucket(1)), ())


def test_settle_unreachable_reports_every_request_and_publishes_nothing():
    one = relation_bucket(1)
    config = core.ConfigBucket("b")
    invalid = core.InvalidName("a b")
    plan = core.BucketPlan(requests=(config, one), invalid=(invalid,))
    settlement = core.settle_unreachable(plan, "refused")
    assert settlement.publications == ()
    assert settlement.failures == (
        invalid,
        core.Unreachable(config, "refused"),
        core.Unreachable(one, "refused"),
    )


# --- Retrying ------------------------------------------------------------------------------


def settlement_of(*failures):
    return core.Settlement(publications=(), failures=failures)


def test_nothing_failed_nothing_to_retry():
    assert core.next_retry(settlement_of(), 0) == core.GiveUp()


def test_only_the_buckets_that_may_heal_are_retried():
    one, two, three = relation_bucket(1), relation_bucket(2), relation_bucket(3)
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
    failures = (core.Rejected(core.ConfigBucket("b"), 403), core.InvalidName("a b"))
    assert core.next_retry(settlement_of(*failures), 0) == core.GiveUp()


def test_retries_are_numbered_and_limited():
    failure = core.Unreachable(core.ConfigBucket("b"), "refused")
    numbers = []
    for done in range(core.BUCKET_RETRIES + 1):
        step = core.next_retry(settlement_of(failure), done)
        numbers.append(step.number if isinstance(step, core.RetryNow) else None)
    assert numbers == [1, 2, 3, None]


def test_retry_message_counts_the_retries():
    failure = core.Unreachable(core.ConfigBucket("b"), "refused")
    step = core.next_retry(settlement_of(failure), 1)
    assert isinstance(step, core.RetryNow)
    assert step.message == "Retrying bucket creation (2/3)"


# --- Unit state ----------------------------------------------------------------------------

REFUSED = core.Unreachable(core.ConfigBucket("b"), "refused")
FORBIDDEN = core.Rejected(core.ConfigBucket("b"), 403)


def test_a_non_leader_is_not_supported_whatever_else_is_going_on():
    state = core.unit_state(unit(leader=False, pebble=False), settlement_of(REFUSED, FORBIDDEN))
    assert state == core.NotLeader()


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
    other = core.Unreachable(core.ConfigBucket("c"), "refused")
    server = core.ServerError(core.ConfigBucket("d"), 503)
    state = core.unit_state(unit(), settlement_of(server, REFUSED, other))
    assert isinstance(state, core.WaitingForS3)
    assert state.message == "Cannot create bucket 'd': HTTP 503; S3 endpoint unreachable: refused"


def test_healthy_when_pebble_is_up_and_nothing_failed():
    assert core.unit_state(unit(), settlement_of()) == core.Healthy()


def test_nothing_is_known_about_buckets_that_were_not_attempted():
    assert core.unit_state(unit(), core.NotAssessed()) == core.NotAssessed()


def test_a_non_leader_and_missing_pebble_are_reported_even_when_buckets_were_not_attempted():
    assert core.unit_state(unit(leader=False), core.NotAssessed()) == core.NotLeader()
    assert core.unit_state(unit(pebble=False), core.NotAssessed()) == core.WaitingForPebble()


def test_a_scaled_out_unit_is_blocked_before_anything_else():
    state = core.unit_state(unit(planned_units=2, leader=False), settlement_of(FORBIDDEN))
    assert state == core.ScaledOut()


def test_a_failed_workload_is_reported_on_one_line():
    failure = core.WorkloadFailed("cannot perform the following tasks:\n- Start service")
    assert core.unit_state(unit(), failure) == failure
    assert failure.message == (
        "Workload failed to start: cannot perform the following tasks: - Start service"
    )


def test_a_failed_workload_comes_after_the_gate():
    failure = core.WorkloadFailed("boom")
    assert core.unit_state(unit(leader=False), failure) == core.NotLeader()
    assert core.unit_state(unit(pebble=False), failure) == core.WaitingForPebble()


# --- Unit status ---------------------------------------------------------------------------


def test_an_admin_is_asked_to_act_with_blocked():
    for state in (
        core.ScaledOut(),
        core.NotLeader(),
        core.WorkloadFailed("boom"),
        core.BucketsRejected((FORBIDDEN,)),
    ):
        assert core.unit_status(state) == core.ShowBlocked(state.message)


def test_a_unit_that_may_heal_by_itself_is_waiting():
    for state in (core.WaitingForPebble(), core.WaitingForS3((REFUSED,))):
        assert core.unit_status(state) == core.ShowWaiting(state.message)


def test_a_healthy_unit_is_active():
    assert core.unit_status(core.Healthy()) == core.ShowActive()


def test_the_status_is_kept_when_nothing_new_is_known():
    assert core.unit_status(core.NotAssessed()) == core.KeepStatus()


# --- Weed shell ----------------------------------------------------------------------------

SHELL_HEADER = "master: localhost:9333 filer: localhost:8888\n"


def test_shell_commands_run_in_one_session_against_the_servers_of_the_charm():
    request = core.plan_shell("lock\n  s3.bucket.list \n\n")

    assert request == core.ShellRequest(
        argv=("/usr/bin/weed", "shell", "-master=localhost:9333", "-filer=localhost:8888"),
        stdin="lock\ns3.bucket.list\n",
        commands=2,
    )


@pytest.mark.parametrize("command", ["", "  \n\t\n"])
def test_a_blank_command_is_nothing_to_run(command):
    assert core.plan_shell(command) == core.NothingToRun()


def shell_output(command, stdout):
    request = core.plan_shell(command)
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
    request = core.plan_shell("bogus")

    report = core.report_shell(request, core.ShellRan(f"{SHELL_HEADER}> > ", stderr))

    assert report == core.ShellReport(output="", messages="unknown command: bogus")
    assert report.to_results() == {"output": "", "messages": "unknown command: bogus"}


def test_there_is_no_messages_result_without_messages():
    report = core.ShellReport(output="default-bucket", messages="")

    assert report.to_results() == {"output": "default-bucket"}


def test_a_failed_shell_is_reported_on_one_line():
    failure = core.ShellFailed("non-zero exit code 1\nstderr=boom")

    assert failure.message == "weed shell failed: non-zero exit code 1 stderr=boom"
