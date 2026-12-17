# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Steps about the workload: the Pebble container, its layer and service, the weed commands that
# run in it, and what the weed shell action does there.

import re
from pathlib import Path
from unittest.mock import Mock, patch

import ops
from pytest_bdd import given, parsers, then
from support import (
    S3_CHECK,
    WEED_SHELL,
    WEED_VERSION,
    expand,
    hook_event,
    unescape,
    with_container,
    with_exec,
)

import core

CHANGE = {
    "id": "1",
    "kind": "replan",
    "summary": "Replan service",
    "status": "Error",
    "ready": True,
    "spawn-time": "2025-01-01T00:00:00Z",
}

START_FAILURE = ops.pebble.ChangeError(
    "replan failed:\n- exited quickly",
    ops.pebble.Change.from_dict(CHANGE),
)

PEBBLE_ERRORS = {
    "an API error": ops.pebble.APIError({}, 500, "Internal Server Error", "boom"),
    "a change error": ops.pebble.ChangeError("boom", ops.pebble.Change.from_dict(CHANGE)),
    "a timeout": ops.pebble.TimeoutError("took too long"),
    "a lost connection": ops.pebble.ConnectionError("pebble went away"),
}

S3_CHECK_LAYER = ops.pebble.Layer(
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

WEED_COMMANDS = {"version": WEED_VERSION, "shell": WEED_SHELL}

SERVICE_STATUSES = {
    "running": ops.pebble.ServiceStatus.ACTIVE,
    "stopped": ops.pebble.ServiceStatus.INACTIVE,
}

# --- Given ---------------------------------------------------------------------------------


@given("pebble is not reachable", target_fixture="state")
def given_pebble_is_not_reachable(state):
    return with_container(state, can_connect=False)


@given(
    parsers.parse('the "{hook}" hook has run while the workload failed to start'),
    target_fixture="state",
)
def given_the_hook_has_run_while_the_workload_failed_to_start(ctx, state, hook):
    with patch("ops.model.Container.replan", side_effect=START_FAILURE):
        return ctx.run(hook_event(ctx, state, hook), state)


@given("the admin has stopped the workload", target_fixture="state")
def given_the_admin_has_stopped_the_workload(state):
    return with_container(
        state, service_statuses={"seaweedfs": ops.pebble.ServiceStatus.INACTIVE}
    )


@given('the workload has its "s3-online" pebble check', target_fixture="state")
def given_the_workload_has_its_pebble_check(state):
    return with_container(
        state, layers={"s3": S3_CHECK_LAYER}, check_infos=frozenset({S3_CHECK})
    )


@given("the workload fails to start")
def given_the_workload_fails_to_start(monkeypatch):
    monkeypatch.setattr("ops.model.Container.replan", Mock(side_effect=START_FAILURE))


@given(parsers.parse("pebble fails to run commands with {error}"))
def given_pebble_fails_to_run_commands(monkeypatch, error):
    monkeypatch.setattr("ops.model.Container.exec", Mock(side_effect=PEBBLE_ERRORS[error]))


@given(
    parsers.re(r"weed (?P<command>version|shell) exits with code (?P<code>\d+)"),
    converters={"code": int},
    target_fixture="state",
)
def given_weed_exits_with_code(state, command, code):
    return with_exec(state, WEED_COMMANDS[command], return_code=code)


@given(parsers.parse('weed shell prints "{stdout}"'), target_fixture="state")
def given_weed_shell_prints(state, stdout):
    return with_exec(state, WEED_SHELL, stdout=unescape(expand(state, stdout)))


@given(parsers.parse('weed shell says "{stderr}" on stderr'), target_fixture="state")
def given_weed_shell_says_on_stderr(state, stderr):
    return with_exec(state, WEED_SHELL, stderr=unescape(stderr))


@given(parsers.re(r"the storage of the unit holds (?P<what>a|no) volume"))
def given_the_storage_of_the_unit_holds_a_volume(state, what):
    if what == "a":
        data = Path(state.get_container("seaweedfs").mounts["data"].source)
        (data / "config-bucket_3.dat").touch()


@given("the storage of the unit holds an EC shard")
def given_the_storage_of_the_unit_holds_an_ec_shard(state):
    data = Path(state.get_container("seaweedfs").mounts["data"].source)
    (data / "config-bucket_3.ec00").touch()


@given("the storage of the unit cannot be listed")
def given_the_storage_of_the_unit_cannot_be_listed(monkeypatch):
    def list_files(self, path, *, pattern=None, itself=False):
        raise RuntimeError("the storage should not be listed")

    monkeypatch.setattr("ops.model.Container.list_files", list_files)


@given("the evacuation moves every volume off the unit")
def given_the_evacuation_moves_every_volume_off_the_unit(monkeypatch):
    # The unit holds a volume when the hook starts, and none once the volumes were moved.
    calls = {
        core.VOLUME_FILES: iter(([Mock()], [])),
        core.EC_SHARD_FILES: iter(([], [])),
    }

    def list_files(self, path, *, pattern=None, itself=False):
        return next(calls[pattern])

    monkeypatch.setattr("ops.model.Container.list_files", list_files)


# --- Then ----------------------------------------------------------------------------------


@then(parsers.re(r"the workload is (?P<negation>not )?configured"))
def then_the_workload_is_configured(ctx, state, negation):
    seaweedfs = state.get_container("seaweedfs")
    configured = negation is None
    assert (seaweedfs.get_filesystem(ctx) / "config/s3.json").exists() == configured
    assert ("seaweedfs" in seaweedfs.layers) == configured


@then(parsers.re(r"the workload is (?P<status>running|stopped)"))
def then_the_workload_is(state, status):
    seaweedfs = state.get_container("seaweedfs")
    assert seaweedfs.service_statuses["seaweedfs"] == SERVICE_STATUSES[status]


# `{version}` of `parsers.parse` is never empty, and no version may be shown.
@then(parsers.re(r'the workload version is "(?P<version>[^"]*)"'))
def then_the_workload_version_is(state, version):
    assert state.workload_version == version


# `{value}` of `parsers.parse` is never empty, and a variable may be.
@then(
    parsers.re(
        r'the environment variable "(?P<name>[^"]*)" of the workload is "(?P<value>[^"]*)"'
    )
)
def then_the_environment_variable_of_the_workload_is(state, name, value):
    layer = state.get_container("seaweedfs").layers["seaweedfs"]
    assert layer.services["seaweedfs"].environment[name] == expand(state, value)


@then(parsers.parse('the workload has no environment variable "{name}"'))
def then_the_workload_has_no_environment_variable(state, name):
    layer = state.get_container("seaweedfs").layers["seaweedfs"]
    assert name not in layer.services["seaweedfs"].environment


@then(
    parsers.re(r'the workload command (?P<negation>does not have|has) "(?P<token>[^"]*)"')
)
def then_the_workload_command_has(state, negation, token):
    layer = state.get_container("seaweedfs").layers["seaweedfs"]
    command = layer.services["seaweedfs"].command
    assert (expand(state, token) in command.split()) == (negation == "has")


@then("the pebble layers are unchanged")
def then_the_pebble_layers_are_unchanged(state, hook_inputs):
    before = hook_inputs[-1].get_container("seaweedfs")
    assert before.layers == state.get_container("seaweedfs").layers


@then("weed shell is run against the charm's master and filer")
def then_weed_shell_is_run_against_the_masters_and_filer(ctx):
    [session] = ctx.exec_history["seaweedfs"]
    assert session.command == list(WEED_SHELL)


@then(parsers.parse('weed shell is typed "{stdin}"'))
def then_weed_shell_is_typed(ctx, state, stdin):
    [session] = ctx.exec_history["seaweedfs"]
    assert session.stdin == unescape(expand(state, stdin))


@then("nothing is run in the workload container")
def then_nothing_is_run_in_the_workload_container(ctx):
    assert not ctx.exec_history.get("seaweedfs")


@then("the weed shell sessions are, in order:")
def then_the_weed_shell_sessions_are(ctx, state, datatable):
    sessions = ctx.exec_history["seaweedfs"]
    assert [session.command for session in sessions] == [list(WEED_SHELL)] * len(sessions)
    stdins = [unescape(expand(state, row[0])) for row in datatable]
    assert [session.stdin for session in sessions] == stdins


@then(parsers.re(r"weed shell runs (?P<n>\d+) sessions?"), converters={"n": int})
def then_weed_shell_runs_n_sessions(ctx, n):
    assert len(ctx.exec_history["seaweedfs"]) == n


@then(parsers.parse('a warning matching "{pattern}" is logged'))
def then_a_warning_matching_is_logged(ctx, pattern):
    warnings = [line.message for line in ctx.juju_log if line.level == "WARNING"]
    assert any(re.search(pattern, message) for message in warnings), warnings


@then(parsers.parse('an error matching "{pattern}" is logged'))
def then_an_error_matching_is_logged(ctx, pattern):
    errors = [line.message for line in ctx.juju_log if line.level == "ERROR"]
    assert any(re.search(pattern, message) for message in errors), errors
