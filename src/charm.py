#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application.

This module is the imperative shell: it fetches facts from the outside world (Juju, Pebble, the
S3 endpoint, the environment), hands them to the functional core in `core.py`, and applies what
comes back. Decisions live in the core; keep them out of here.

Scaling is not supported: with more than one planned unit every unit is blocked and idle, and
with one, only the leader does anything (see `core.gate`).
"""

import logging
import os
import socket
from functools import cached_property
from time import sleep
from typing import assert_never

import ops
from charms.data_platform_libs.v0.s3 import S3Provider
from cosl.reconciler import all_events, observe_events

import core
from utils import create_bucket, probe_s3, wait_for_s3

logger = logging.getLogger(__name__)

# Every event that Juju can send to the charm: all the hook events, and the actions.
OBSERVED_EVENTS = {*all_events, ops.ActionEvent}


class _S3Publisher(S3Provider):
    """The s3 lib's provider, for its setters only: without the observer its `__init__` adds.

    The charm reconciles the relation data itself, on every event that may change it (see
    `SeaweedfsK8S.dispatcher`). The lib's `relation_changed` observer would only write a `data`
    bookkeeping key into our databag and emit `credentials_requested`, which nothing observes.
    """

    def __init__(self, charm: ops.CharmBase, relation_name: str):
        # Skip `S3Provider.__init__`, which registers the observer: initialize the `ops.Object`,
        # then set what the setters read (through `update_connection_info`), as the lib does.
        super(S3Provider, self).__init__(charm, relation_name)
        self.charm = charm
        self.local_app = charm.model.app
        self.local_unit = charm.unit
        self.relation_name = relation_name


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # Fetched once, so that every decision in this hook is made on the same facts.
        self._unit_facts = self._fetch_unit_facts()
        # What this hook came to; read by `_update_unit_status`. Until a reconcile has attempted
        # something, nothing new is known, so the status is left as it was.
        self._outcome: core.HookOutcome = core.NotAssessed()
        observe_events(self, OBSERVED_EVENTS, self.dispatcher)

    # Dispatch

    def dispatcher(self, event: ops.EventBase):
        """Decide what to do for any Juju event, by the name of the hook (or action) being run."""
        context = ops.jujucontext.JujuContext.from_environ()
        match context:
            case ops.jujucontext.JujuContext(action_name="reconcile"):
                assert isinstance(event, ops.ActionEvent)
                self._on_reconcile_action(event)
            case ops.jujucontext.JujuContext(action_name="shell"):
                assert isinstance(event, ops.ActionEvent)
                self._on_shell_action(event)
            # The workload (config file, pebble layer, service) is restored only when it may be
            # gone or out of date: the container restarted, a new leader, a new charm revision.
            # On every other hook it is left as it is, so that what an admin does to it by hand
            # while troubleshooting is not reverted at the next `update-status`.
            case ops.jujucontext.JujuContext(
                hook_name="leader-elected" | "upgrade-charm" | "seaweedfs-pebble-ready"
            ):
                self._reconcile(core.ReconcileAll())
            # The buckets and relation data are cheap and idempotent: reconcile them on the
            # events that may change what they should be, and periodically.
            case ops.jujucontext.JujuContext(
                hook_name=(
                    "update-status"
                    | "config-changed"
                    | "seaweedfs-pebble-check-failed"
                    | "seaweedfs-pebble-check-recovered"
                    | "s3-credentials-relation-created"
                    | "s3-credentials-relation-changed"
                    | "s3-credentials-relation-broken"
                )
            ):
                self._reconcile(core.ReconcileBuckets())
            case _:
                pass

        self._update_unit_status()

    # Event handlers

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Reconcile everything, regardless of the triggering event."""
        self._reconcile(core.ReconcileAll())

        state = self._unit_state()
        match state:
            case core.Healthy():
                event.set_results({"buckets": ", ".join(self._existing_buckets())})
            case core.NotAssessed():
                pass  # nothing was attempted, so there is nothing to report
            case _:
                event.fail(state.message)

    def _on_shell_action(self, event: ops.ActionEvent):
        """Run `weed shell` commands in the workload container, and return what they printed."""
        gated = core.gate(self._unit_facts)
        if not isinstance(gated, core.Ready):
            event.fail(gated.message)
            return

        request = core.plan_shell(str(event.params["command"]))
        if isinstance(request, core.NothingToRun):
            event.fail(request.message)
            return

        outcome = self._run_shell(request)
        match outcome:
            case core.ShellRan():
                event.set_results(core.report_shell(request, outcome).to_results())
            case core.ShellFailed():
                event.fail(outcome.message)
            case other:
                assert_never(other)

    def _run_shell(self, request: core.ShellRequest) -> core.ShellOutcome:
        try:
            stdout, stderr = self._container.exec(
                list(request.argv), stdin=request.stdin, timeout=core.SHELL_TIMEOUT
            ).wait_output()
        except ops.pebble.Error as e:
            logger.warning("weed shell failed: %s", e)
            return core.ShellFailed(str(e))
        return core.ShellRan(stdout, stderr or "")

    def _existing_buckets(self) -> list[str]:
        """Return the names of the buckets the reconcile left in place."""
        assert isinstance(self._outcome, core.Settlement)  # a healthy reconcile has settled
        return list(self._outcome.buckets)

    # Fetch

    @property
    def _container(self) -> ops.Container:
        return self.unit.get_container(core.CONTAINER_NAME)

    def _fetch_unit_facts(self) -> core.UnitFacts:
        return core.UnitFacts(
            leadership=core.Leader() if self.unit.is_leader() else core.NotLeader(),
            pebble=core.Connected() if self._container.can_connect() else core.WaitingForPebble(),
            planned_units=self.app.planned_units(),
        )

    def _fetch_proxy_env(self) -> core.ProxyEnv:
        return core.ProxyEnv(
            https=os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            http=os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            no_proxy=os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        )

    def _fetch_workload_version(self) -> core.WorkloadVersion:
        try:
            output, _ = self._container.exec(
                [core.WEED_PATH, "version"], timeout=30
            ).wait_output()
        except ops.pebble.Error as e:
            # The version is only a label: do not let it stop the reconcile.
            logger.warning("Cannot read the workload version: %s", e)
            return core.UnknownVersion()
        return core.parse_workload_version(output)

    def _fetch_bucket_facts(self, relations: list[ops.Relation]) -> core.BucketFacts:
        # Looking up the host name takes a while; do it only if there is a relation to tell it to.
        host = socket.getfqdn() if relations else ""
        # An option that was set to an empty string is as good as not set.
        config_bucket = self.model.config.get("bucket")
        return core.BucketFacts(
            config_bucket=str(config_bucket) if config_bucket else None,
            endpoint_host=host,
            relations=tuple(
                core.RelationFact(
                    id=relation.id,
                    name=relation.name,
                    active=relation.active,
                    requested_bucket=self._fetch_requested_bucket(relation),
                )
                for relation in relations
            ),
        )

    def _fetch_requested_bucket(self, relation: ops.Relation) -> str:
        # Of a relation that is going away, the data of the other side may already be gone.
        if not relation.active or relation.app is None:
            return ""
        return relation.data[relation.app].get("bucket", "")

    def _unit_state(self) -> core.UnitState:
        return core.unit_state(self._unit_facts, self._outcome)

    # Apply

    def _reconcile(self, scope: core.Scope):
        match core.gate(self._unit_facts):
            case core.Ready():
                self._reconcile_ready(scope)
            case core.ScaledOut() | core.NotLeader() | core.WaitingForPebble():
                pass
            case other:
                assert_never(other)

    def _reconcile_ready(self, scope: core.Scope):
        match scope:
            case core.ReconcileAll():
                answer = self._configure_workload()
            case core.ReconcileBuckets():
                # The workload was not touched, so there is nothing to wait for: one look.
                answer = probe_s3()
            case other:
                assert_never(other)

        if isinstance(answer, core.WorkloadFailed):
            self._outcome = answer
        else:
            self._outcome = self._reconcile_buckets(answer)

    def _configure_workload(self) -> core.S3Response | core.WorkloadFailed:
        """Push the config, add the pebble layer, replan, and wait until S3 answers."""
        plan = core.plan_workload(self._fetch_proxy_env())

        self._container.push(core.CONFIG_PATH, plan.config_text, make_dirs=True)
        self._container.add_layer(core.CONTAINER_NAME, plan.layer_json, combine=True)
        try:
            self._container.replan()
        except ops.pebble.ChangeError as e:
            logger.warning("The workload failed to start: %s", e)
            return core.WorkloadFailed(e.err)
        self.unit.set_workload_version(self._fetch_workload_version().label)

        # The workload may still be starting after the replan.
        return wait_for_s3()

    def _reconcile_buckets(self, answer: core.S3Response) -> core.Settlement:
        """Create the buckets and publish the data of those that exist.

        If S3 did not answer after the replan, nothing is attempted: every request would only
        burn its timeout and its retries.
        """
        relations = self.model.relations[core.RELATION_NAME]
        plan = core.plan_buckets(self._fetch_bucket_facts(relations))

        match answer:
            case core.NoReply(reason=reason):
                settlement = core.settle_unreachable(plan, reason)
            case core.HttpReply():
                settlement = self._create_buckets(plan)
            case other:
                assert_never(other)

        for publication in settlement.publications:
            self._publish(publication)
        if settlement.failures:
            logger.warning("Bucket failures: %s", core.summarize(settlement.failures))
        return settlement

    @cached_property
    def _s3(self) -> _S3Publisher:
        # Created on first use, while publishing; once per hook, as ops allows only one.
        return _S3Publisher(self, core.RELATION_NAME)

    def _publish(self, publication: core.Publication):
        """Write the relation data of a bucket that exists."""
        relation_id, credentials = publication.relation_id, publication.credentials
        self._s3.set_bucket(relation_id, credentials.bucket)
        self._s3.set_endpoint(relation_id, credentials.endpoint)
        self._s3.set_access_key(relation_id, credentials.access_key)
        self._s3.set_secret_key(relation_id, credentials.secret_key)

    def _create_buckets(self, plan: core.BucketPlan) -> core.Settlement:
        """Attempt the buckets, retrying as the core says."""
        attempts = self._attempt(plan.requests)
        settlement = core.settle(plan, attempts)
        retries_done = 0
        step = core.next_retry(settlement, retries_done)
        while isinstance(step, core.RetryNow):
            # Transient: the status set at the end of the hook overwrites this one. It exists
            # so that a watcher sees, while the retries pause, that something is happening.
            self.unit.status = ops.MaintenanceStatus(step.message)
            sleep(step.delay)
            attempts += self._attempt(step.requests)
            settlement = core.settle(plan, attempts)
            retries_done += 1
            step = core.next_retry(settlement, retries_done)
        return settlement

    def _attempt(self, requests: tuple[core.BucketRequest, ...]) -> tuple[core.Attempt, ...]:
        return tuple(core.Attempt(request, create_bucket(request.name)) for request in requests)

    def _update_unit_status(self):
        """Show the status of the unit; runs at the end of every hook, whatever the hook."""
        match core.unit_status(self._unit_state()):
            case core.ShowBlocked(message):
                self.unit.status = ops.BlockedStatus(message)
            case core.ShowWaiting(message):
                self.unit.status = ops.WaitingStatus(message)
            case core.ShowActive():
                self.unit.status = ops.ActiveStatus()
            case core.KeepStatus():
                pass
            case other:
                assert_never(other)


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
