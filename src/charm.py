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
from time import sleep
from typing import assert_never

import ops
from cosl.reconciler import all_events, observe_events

import core
from utils import create_bucket, wait_for_s3

logger = logging.getLogger(__name__)

# Every event that Juju can send to the charm: all the hook events, and the actions.
OBSERVED_EVENTS = {*all_events, ops.ActionEvent}


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # Fetched once, so that every decision in this hook is made on the same facts.
        self._unit_facts = self._fetch_unit_facts()
        # What this hook came to; read by collect-status. Until a reconcile has attempted
        # something, nothing new is known, so the status is left as it was.
        self._outcome: core.HookOutcome = core.NotAssessed()
        observe_events(self, OBSERVED_EVENTS, self.dispatcher)
        # Not a Juju event: ops emits it by itself after every hook, so it is not dispatched on
        # the name of the hook.
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)

    # Dispatch

    def dispatcher(self, event: ops.EventBase):
        """Decide what to do for any Juju event, by the name of the hook (or action) being run."""
        match ops.jujucontext.JujuContext.from_environ():
            case ops.jujucontext.JujuContext(action_name="reconcile"):
                assert isinstance(event, ops.ActionEvent)
                self._on_reconcile_action(event)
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
                    | "s3-credentials-relation-broken"
                )
            ):
                self._reconcile(core.ReconcileBuckets())
            case _:
                pass

    # Event handlers

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Reconcile everything, regardless of the triggering event."""
        self._reconcile(core.ReconcileAll())

        state = self._unit_state()
        if not isinstance(state, core.Healthy | core.NotAssessed):
            event.fail(state.message)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        state = self._unit_state()
        match state:
            case (
                core.ScaledOut()
                | core.NotLeader()
                | core.WorkloadFailed()
                | core.BucketsRejected()
            ):
                event.add_status(ops.BlockedStatus(state.message))
            case core.WaitingForPebble() | core.WaitingForS3():
                event.add_status(ops.WaitingStatus(state.message))
            case core.NotAssessed():
                pass  # keep the previous status
            case core.Healthy():
                event.add_status(ops.ActiveStatus())
            case other:
                assert_never(other)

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
                ["/usr/bin/weed", "version"], timeout=30
            ).wait_output()
        except ops.pebble.Error as e:
            # The version is only a label: do not let it stop the reconcile.
            logger.warning("Cannot read the workload version: %s", e)
            return core.UnknownVersion()
        return core.parse_workload_version(output)

    def _fetch_bucket_facts(self, relations: dict[int, ops.Relation]) -> core.BucketFacts:
        # Looking up the host name takes a while; do it only if there is a relation to tell it to.
        host = socket.getfqdn() if relations else ""
        return core.BucketFacts(
            config_bucket=str(self.model.config["bucket"]),
            relations=tuple(
                core.RelationFact(
                    id=relation.id,
                    name=relation.name,
                    active=relation.active,
                    endpoint_host=host,
                )
                for relation in relations.values()
            ),
        )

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
                s3 = self._configure_workload()
            case core.ReconcileBuckets():
                # The workload was not touched, so there is nothing to wait for: just look.
                s3 = wait_for_s3(timeout=0)
            case other:
                assert_never(other)

        if isinstance(s3, core.WorkloadFailed):
            self._outcome = s3
        else:
            self._outcome = self._reconcile_buckets(s3)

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

    def _reconcile_buckets(self, s3: core.S3Response) -> core.Settlement:
        """Create the buckets and publish the data of those that exist.

        If S3 did not answer after the replan, nothing is attempted: every request would only
        burn its timeout and its retries.
        """
        relations = {
            relation.id: relation for relation in self.model.relations[core.RELATION_NAME]
        }
        plan = core.plan_buckets(self._fetch_bucket_facts(relations))

        match s3:
            case core.NoReply(reason=reason):
                settlement = core.settle_unreachable(plan, reason)
            case core.HttpReply():
                settlement = self._create_buckets(plan)
            case other:
                assert_never(other)

        for bucket in settlement.publications:
            relations[bucket.relation_id].data[self.app].update(bucket.credentials.to_databag())
        if settlement.failures:
            logger.warning("Bucket failures: %s", core.summarize(settlement.failures))
        return settlement

    def _create_buckets(self, plan: core.BucketPlan) -> core.Settlement:
        """Attempt the buckets, retrying as the core says."""
        attempts = self._attempt(plan.requests)
        settlement = core.settle(plan, attempts)
        retries_done = 0
        step = core.next_retry(settlement, retries_done)
        while isinstance(step, core.RetryNow):
            self.unit.status = ops.MaintenanceStatus(step.message)
            sleep(step.delay)
            attempts += self._attempt(step.requests)
            settlement = core.settle(plan, attempts)
            retries_done += 1
            step = core.next_retry(settlement, retries_done)
        return settlement

    def _attempt(self, requests: tuple[core.BucketRequest, ...]) -> tuple[core.Attempt, ...]:
        return tuple(core.Attempt(request, create_bucket(request.name)) for request in requests)


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
