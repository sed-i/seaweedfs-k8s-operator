# Copyright 2025 him
# See LICENSE file for licensing details.
#
# What the fixtures and the steps of the scenarios share: constants, and helpers over
# `ops.testing`. A relation is named after its remote app.

import dataclasses
import re

import ops
import ops.testing as testing

import core

POD_DOMAIN = "seaweedfs-k8s-endpoints.test.svc.cluster.local"


def pod_fqdn(n: int) -> str:
    """Return the FQDN of the pod of ordinal n: where the unit of that ordinal runs."""
    return f"seaweedfs-k8s-{n}.{POD_DOMAIN}"


WEED_VERSION = ("/usr/bin/weed", "version")
WEED_VERSION_STDOUT = "version 30GB 3.97 76452ab59 linux amd64"
WEED_SHELL = ("/usr/bin/weed", "shell", f"-master={pod_fqdn(0)}:9333", "-filer=localhost:8888")

OK = core.HttpReply(200)

S3_CHECK = testing.CheckInfo("s3-online", level=ops.pebble.CheckLevel.READY)

BUCKET_NAME_RULE = (
    "use 3-63 lowercase letters, digits, hyphens or dots, with no two dots in a row, "
    "starting and ending with a letter or digit"
)


def parse_status(text: str) -> ops.StatusBase:
    """Turn "kind: message", or just "kind", into a status."""
    kind, _, message = text.partition(": ")
    return ops.StatusBase.from_name(kind, message)


def unescape(text: str) -> str:
    """Turn a backslash followed by n into a newline, the only escape weed shell text uses."""
    return text.replace("\\n", "\n")


def parse_reply(text: str) -> core.NoReply | core.HttpReply:
    """Turn `no reply: "reason"` or `HTTP 503` into the reply of the S3 endpoint to a request."""
    if no_reply := re.fullmatch(r'no reply: "(.*)"', text):
        return core.NoReply(no_reply[1])
    if http_reply := re.fullmatch(r"HTTP (\d+)", text):
        return core.HttpReply(int(http_reply[1]))
    raise ValueError(f"Not a reply of the S3 endpoint: {text}")


def with_container(state: testing.State, **changes) -> testing.State:
    """Return the state with changes made to its workload container."""
    seaweedfs = state.get_container("seaweedfs")
    return dataclasses.replace(state, containers=[dataclasses.replace(seaweedfs, **changes)])


def with_exec(state: testing.State, command: tuple[str, ...], **changes) -> testing.State:
    """Return the state with changes made to how its workload container runs a command."""
    execs = state.get_container("seaweedfs").execs
    [old] = [exec_ for exec_ in execs if exec_.command_prefix == command]
    return with_container(state, execs=(execs - {old}) | {dataclasses.replace(old, **changes)})


def relation(state: testing.State, remote_app: str) -> testing.Relation:
    return next(
        r
        for r in state.relations
        if isinstance(r, testing.Relation) and r.remote_app_name == remote_app
    )


def peers(state: testing.State) -> testing.PeerRelation:
    return next(r for r in state.relations if isinstance(r, testing.PeerRelation))


def expand(state: testing.State, text: str) -> str:
    """Put the id of a relation, the FQDN of a pod, or the bucket name rule, in place of its name.

    A name in braces: `{mimir}` for the relation named mimir, `{pod 2}` for pod 2, and
    `{cluster domain}` for the domain after the pod name.
    """
    names = {r.remote_app_name: r.id for r in state.relations if isinstance(r, testing.Relation)}
    pods = {f"pod {n}": pod_fqdn(n) for n in range(8)}
    return text.format_map(
        {"bucket name rule": BUCKET_NAME_RULE, "cluster domain": POD_DOMAIN, **pods, **names}
    )


def hook_event(
    ctx: testing.Context, state: testing.State, hook: str, remote_app: str | None = None
):
    """Return the `ops.testing` event of a hook, on the relation of a remote app if it has one."""
    if remote_app is not None:
        event = "relation_" + hook.removeprefix("s3-credentials-relation-")
        return getattr(ctx.on, event)(relation(state, remote_app))
    seaweedfs = state.get_container("seaweedfs")
    match hook:
        case "data-storage-detaching":
            return ctx.on.storage_detaching(state.get_storage("data"))
        case "cluster-relation-joined":
            return ctx.on.relation_joined(peers(state), remote_unit=1)
        case "cluster-relation-departed":
            return ctx.on.relation_departed(peers(state), remote_unit=1, departing_unit=1)
        case "seaweedfs-pebble-ready":
            return ctx.on.pebble_ready(seaweedfs)
        case "seaweedfs-pebble-check-failed":
            return ctx.on.pebble_check_failed(seaweedfs, info=S3_CHECK)
        case "seaweedfs-pebble-check-recovered":
            return ctx.on.pebble_check_recovered(seaweedfs, info=S3_CHECK)
        case _:
            return getattr(ctx.on, hook.replace("-", "_"))()


def run_action(
    ctx: testing.Context,
    event,
    state: testing.State,
    action_failures: list[testing.ActionFailed],
) -> testing.State:
    """Run an action event; a failure is for a Then step to expect, and the state follows it."""
    try:
        return ctx.run(event, state)
    except testing.ActionFailed as failed:
        assert failed.state is not None
        action_failures.append(failed)
        return failed.state
