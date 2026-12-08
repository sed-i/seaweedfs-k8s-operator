# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Steps about what Juju gives the charm and what the charm gives back: config, relations and
# their data, leadership, units, status, hooks and actions.

import dataclasses
import re

import ops
import ops.testing as testing
from pytest_bdd import given, parsers, then, when
from support import expand, hook_event, parse_status, pod_fqdn, relation, run_action, unescape

# --- Given ---------------------------------------------------------------------------------


# `{name}` of `parsers.parse` is never empty, and the option may be.
@given(parsers.re(r'the bucket config option is "(?P<name>[^"]*)"'), target_fixture="state")
def given_the_bucket_config_option_is(state, name):
    return dataclasses.replace(state, config={**state.config, "bucket": name})


@given(parsers.parse("the copies config option is {n:d}"), target_fixture="state")
def given_the_copies_config_option_is(state, n):
    return dataclasses.replace(state, config={**state.config, "copies": n})


@given(
    parsers.re(r'a relation "(?P<name>\w+)"(?: that asks for the bucket "(?P<bucket>[^"]*)")?'),
    target_fixture="state",
)
def given_a_relation(state, name, bucket):
    remote_app_data = {} if bucket is None else {"bucket": bucket}
    related = testing.Relation(
        "s3-credentials", remote_app_name=name, remote_app_data=remote_app_data
    )
    return dataclasses.replace(state, relations=[*state.relations, related])


@given(
    parsers.parse('the relation "{remote_app}" was given the bucket "{bucket}"'),
    target_fixture="state",
)
def given_the_relation_was_given_the_bucket(state, remote_app, bucket):
    related = relation(state, remote_app)
    local_app_data = {**related.local_app_data, "bucket": bucket}
    return dataclasses.replace(
        state,
        relations=[
            dataclasses.replace(rel, local_app_data=local_app_data) if rel is related else rel
            for rel in state.relations
        ],
    )


@given("the units are peers", target_fixture="state")
def given_the_units_are_peers(state):
    peer = testing.PeerRelation("cluster", peers_data={1: {}})
    return dataclasses.replace(state, relations=[*state.relations, peer])


@given(parsers.re(r"the unit is (?P<negation>not )?the leader"), target_fixture="state")
def given_the_unit_is_the_leader(state, negation):
    return dataclasses.replace(state, leader=negation is None)


@given(parsers.parse("the application has {n:d} planned units"), target_fixture="state")
def given_the_application_has_planned_units(state, n):
    return dataclasses.replace(state, planned_units=n)


@given(parsers.parse("the unit is on pod {n:d}"))
def given_the_unit_is_on_pod(fqdn, n):
    fqdn.return_value = pod_fqdn(n)


@given(parsers.parse("the unit status is {status}"), target_fixture="state")
def given_the_unit_status_is(state, status):
    return dataclasses.replace(state, unit_status=parse_status(expand(state, status)))


@given(parsers.parse('the model config "{key}" is "{value}"'))
def given_the_model_config_is(monkeypatch, key, value):
    # `juju-https-proxy` is read from the environment variable `JUJU_CHARM_HTTPS_PROXY`.
    monkeypatch.setenv("JUJU_CHARM_" + key.removeprefix("juju-").replace("-", "_").upper(), value)


@given(parsers.re(r'the "(?P<hook>[^"]*)" hook has run'), target_fixture="state")
@when(
    parsers.re(r'the "(?P<hook>[^"]*)" hook runs(?: for "(?P<remote_app>\w+)")?'),
    target_fixture="state",
)
def the_hook_runs(ctx, state, hook_inputs, hook_failures, hook, remote_app=None):
    hook_inputs.append(state)
    try:
        return ctx.run(hook_event(ctx, state, hook, remote_app), state)
    except testing.errors.UncaughtCharmError as failure:
        # A failure is for a Then step to expect, and the state stays as it was.
        hook_failures.append(failure)
        return state


# --- When ----------------------------------------------------------------------------------


@when(
    parsers.re(
        r'the admin runs the "(?P<action>[^"]*)" action'
        r'(?: with the command "(?P<command>[^"]*)")?'
    ),
    target_fixture="state",
)
def when_the_admin_runs_the_action(ctx, state, action_failures, action, command):
    params = None if command is None else {"command": unescape(command)}
    return run_action(ctx, ctx.on.action(action, params=params), state, action_failures)


@when(
    parsers.parse('the admin sets the bucket config option to "{name}"'), target_fixture="state"
)
def when_the_admin_sets_the_bucket_config_option(ctx, state, name):
    config = {**state.config, "bucket": name}
    return ctx.run(ctx.on.config_changed(), dataclasses.replace(state, config=config))


@when("the admin unsets the bucket config option", target_fixture="state")
def when_the_admin_unsets_the_bucket_config_option(ctx, state):
    config = {key: value for key, value in state.config.items() if key != "bucket"}
    return ctx.run(ctx.on.config_changed(), dataclasses.replace(state, config=config))


@when(parsers.parse("the admin sets the copies config option to {n:d}"), target_fixture="state")
def when_the_admin_sets_the_copies_config_option(ctx, state, n):
    config = {**state.config, "copies": n}
    return ctx.run(ctx.on.config_changed(), dataclasses.replace(state, config=config))


# --- Then ----------------------------------------------------------------------------------


@then(parsers.parse("the unit status is {status}"))
def then_the_unit_status_is(state, status):
    assert state.unit_status == parse_status(expand(state, status))


@then("while retrying, the unit status went through:")
def then_the_unit_status_went_through(ctx, datatable):
    retrying = [s for s in ctx.unit_status_history if isinstance(s, ops.MaintenanceStatus)]
    assert retrying == [parse_status(row[0]) for row in datatable]


@then(
    parsers.re(
        r'"(?P<remote_app>\w+)" is given the (?P<key>bucket|access key|secret key|endpoint)'
        r' "(?P<value>[^"]*)"'
    )
)
def then_the_relation_is_given(state, remote_app, key, value):
    data = relation(state, remote_app).local_app_data
    assert data[key.replace(" ", "-")] == expand(state, value)


@then(parsers.parse('"{remote_app:w}" is given a plain HTTP endpoint on port {port:d}'))
def then_the_relation_is_given_a_plain_http_endpoint(state, remote_app, port):
    endpoint = relation(state, remote_app).local_app_data["endpoint"]
    assert endpoint.startswith("http://")
    assert endpoint.endswith(f":{port}")


@then(parsers.parse('"{remote_app:w}" is given only the keys "{keys}"'))
def then_the_relation_is_given_only_the_keys(state, remote_app, keys):
    assert set(relation(state, remote_app).local_app_data) == set(keys.split(", "))


@then(parsers.parse('"{remote_app:w}" is given nothing'))
def then_the_relation_is_given_nothing(state, remote_app):
    assert relation(state, remote_app).local_app_data == {}


@then(parsers.parse('"{remote_app:w}" is given no bucket'))
def then_the_relation_is_given_no_bucket(state, remote_app):
    assert "bucket" not in relation(state, remote_app).local_app_data


@then(parsers.parse('the action fails with "{reason}"'))
def then_the_action_fails_with(action_failures, reason):
    assert action_failures, "The action did not fail"
    failure = action_failures.pop()
    assert re.search(reason, failure.message), failure.message


@then(parsers.parse('the hook fails with "{reason}"'))
def then_the_hook_fails_with(hook_failures, reason):
    assert hook_failures, "The hook did not fail"
    failure = hook_failures.pop()
    assert re.search(reason, str(failure.__cause__)), failure.__cause__


@then(parsers.parse('the action reports the buckets "{buckets}"'))
def then_the_action_reports_the_buckets(ctx, state, buckets):
    assert ctx.action_results == {"buckets": expand(state, buckets)}


@then("the action returns no results")
def then_the_action_returns_no_results(ctx):
    assert not ctx.action_results


@then(parsers.parse('the action returns the output "{output}" and no messages'))
def then_the_action_returns_the_output(ctx, output):
    assert ctx.action_results == {"output": unescape(output)}


@then(parsers.parse('the action returns no output and the messages "{messages}"'))
def then_the_action_returns_the_messages(ctx, messages):
    assert ctx.action_results == {"output": "", "messages": unescape(messages)}
