# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Steps about the S3 endpoint and the buckets: how it answers, which buckets are created, and
# how bucket creation is retried and logged. The network and the clock are the fakes of the
# fixtures.

from unittest.mock import Mock

from pytest_bdd import given, parsers, then
from support import OK, expand, parse_reply, pod_fqdn

import core

# --- Given ---------------------------------------------------------------------------------


@given(parsers.parse('the S3 endpoint does not come up: "{reason}"'))
def given_the_s3_endpoint_does_not_come_up(probe_s3, wait_for_s3, reason):
    probe_s3.return_value = wait_for_s3.return_value = core.NoReply(reason)


@given(parsers.parse("the S3 endpoint answers HTTP {status:d}"))
def given_the_s3_endpoint_answers_http(probe_s3, wait_for_s3, status):
    probe_s3.return_value = wait_for_s3.return_value = core.HttpReply(status)


@given(parsers.re(r"bucket creation gets (?P<reply>.+?)(?P<once> once)?"))
def given_bucket_creation_gets(create_bucket, reply, once):
    if once:
        create_bucket.side_effect = [parse_reply(reply), OK]
    else:
        create_bucket.return_value = parse_reply(reply)


@given(parsers.parse('creating the bucket "{bucket}" gets {reply}'))
def given_creating_the_bucket_gets(state, create_bucket, bucket, reply):
    failing, failure = expand(state, bucket), parse_reply(reply)
    create_bucket.side_effect = lambda name, **_: failure if name == failing else OK


# --- Then ----------------------------------------------------------------------------------


def created(create_bucket: Mock) -> list[str]:
    return [call.args[0] for call in create_bucket.call_args_list]


@then("no bucket is created")
def then_no_bucket_is_created(create_bucket):
    create_bucket.assert_not_called()


@then("the buckets are created at the S3 endpoint of pod 0")
def then_the_buckets_are_created_at_the_s3_endpoint_of_pod_0(create_bucket):
    assert create_bucket.called
    assert all(call.kwargs == {"host": pod_fqdn(0)} for call in create_bucket.call_args_list)


@then(parsers.parse('the bucket "{names}" is created'))
@then(parsers.parse('the buckets "{names}" are created'))
def then_the_buckets_are_created(state, create_bucket, names):
    # The relations come in no particular order.
    assert sorted(created(create_bucket)) == sorted(expand(state, names).split(", "))


@then(
    parsers.re(r'the bucket "(?P<name>[^"]*)" is created (?P<n>\d+) times?'),
    converters={"n": int},
)
def then_the_bucket_is_created_n_times(state, create_bucket, name, n):
    assert created(create_bucket).count(expand(state, name)) == n


@then(
    parsers.re(r"bucket creation is (?P<what>attempted|retried) (?P<n>\d+) times?"),
    converters={"n": int},
)
def then_bucket_creation_is_attempted_or_retried(create_bucket, sleep, what, n):
    # There is one pause before each retry.
    fake = {"attempted": create_bucket, "retried": sleep}[what]
    assert fake.call_count == n


@then("the buckets are created once the S3 endpoint answers")
def then_the_buckets_are_created_once_the_s3_endpoint_answers(network, create_bucket):
    kinds = [name for name, _, _ in network.mock_calls]
    assert create_bucket.called
    assert kinds == ["wait_for_s3"] + ["create_bucket"] * create_bucket.call_count


@then(parsers.re(r"the S3 endpoint is (?P<negation>not )?waited for"))
def then_the_s3_endpoint_is_waited_for(wait_for_s3, negation):
    assert wait_for_s3.call_count == (0 if negation else 1)


@then("the S3 endpoint is probed, not waited for")
def then_the_s3_endpoint_is_probed(probe_s3, wait_for_s3):
    probe_s3.assert_called_once_with()
    wait_for_s3.assert_not_called()


@then(parsers.parse('the bucket failures are logged once, as "{message}"'))
def then_the_bucket_failures_are_logged_once(ctx, message):
    warnings = [
        line.message
        for line in ctx.juju_log
        if line.level == "WARNING" and "Bucket failures" in line.message
    ]
    assert warnings == [message]


@then("no warning is logged")
def then_no_warning_is_logged(ctx):
    assert not [line for line in ctx.juju_log if line.level == "WARNING"]
