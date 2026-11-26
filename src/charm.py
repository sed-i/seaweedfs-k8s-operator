#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application.

This module is the imperative shell: it fetches facts from the outside world (Juju, Pebble, the
S3 endpoint, the environment), hands them to the functional core in `core.py`, and applies what
comes back. Decisions live in the core; keep them out of here.

Scaling is not supported: only the leader unit does anything (see `core.NotLeader`).
"""

import logging
import os
import socket
from time import sleep
from typing import assert_never

import ops
from cosl.reconciler import observe_events, reconcilable_events_k8s
from ops.pebble import APIError, ExecError

import core
from utils import create_bucket, wait_for_s3

logger = logging.getLogger(__name__)


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # Fetched once, so that every decision in this hook is made on the same facts.
        self._unit_facts = self._fetch_unit_facts()
        # What went wrong with the buckets in this hook; read by collect-status.
        self._failures: tuple[core.BucketFailure, ...] = ()
        framework.observe(self.on.reconcile_action, self._on_reconcile_action)
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)
        # Reconcile on nearly every event: replanning an unchanged pebble plan restarts nothing,
        # and creating a bucket is idempotent.
        # - `upgrade-charm` is added: the new charm revision may bring a new layer.
        # - `stop` is skipped: the pod is going away, so there is nothing to reconcile.
        observe_events(
            self,
            (reconcilable_events_k8s | {ops.charm.UpgradeCharmEvent}) - {ops.charm.StopEvent},
            self._on_reconcile_event,
        )

    # Event handlers

    def _on_reconcile_event(self, _: ops.EventBase):
        """Reconcile the workload, the buckets and the relation data, whatever the event."""
        self._reconcile()

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Re-run the full reconcile logic, regardless of the triggering event."""
        self._reconcile()

        state = self._unit_state()
        if not isinstance(state, core.Healthy):
            event.fail(state.message)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        state = self._unit_state()
        match state:
            case core.NotLeader() | core.BucketsRejected():
                event.add_status(ops.BlockedStatus(state.message))
            case core.WaitingForPebble() | core.WaitingForS3():
                event.add_status(ops.WaitingStatus(state.message))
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
        )

    def _fetch_proxy_env(self) -> core.ProxyEnv:
        return core.ProxyEnv(
            https=os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            http=os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            no_proxy=os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        )

    def _fetch_workload_version(self) -> core.WorkloadVersion:
        # `ChangeError` (the process could not start or run) and `TimeoutError` (`weed version`
        # took over 30s) are deliberately not caught. We want those to put the unit in error
        # state: it is fine for the charm to error out when pebble fails at such a simple
        # thing. Juju will retry the hook.
        container = self._container
        try:
            output, _ = container.exec(["/usr/bin/weed", "version"], timeout=30).wait_output()
        except (APIError, ExecError):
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
        return core.unit_state(self._unit_facts, self._failures)

    # Apply

    def _reconcile(self):
        match core.plan_hook(self._unit_facts):
            case core.Skip():
                pass
            case core.Reconcile():
                self._configure_workload()
                self._reconcile_buckets()
            case other:
                assert_never(other)

    def _configure_workload(self):
        """Push the config, add the pebble layer, replan, and wait until S3 answers."""
        proxy = self._fetch_proxy_env()
        version = self._fetch_workload_version()
        plan = core.plan_workload(proxy)

        self._container.push(core.CONFIG_PATH, plan.config_text, make_dirs=True)
        self._container.add_layer(core.CONTAINER_NAME, plan.layer_json, combine=True)
        self._container.replan()
        self.unit.set_workload_version(version.label)

        # The workload may still be starting after the replan.
        logger.debug("S3 endpoint after replan: %s", wait_for_s3())

    def _reconcile_buckets(self):
        """Create the buckets, retrying as the core says; publish the data of those that exist."""
        relations = {
            relation.id: relation for relation in self.model.relations[core.RELATION_NAME]
        }
        plan = core.plan_buckets(self._fetch_bucket_facts(relations))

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

        for bucket in settlement.publications:
            relations[bucket.relation_id].data[self.app].update(bucket.credentials.to_databag())
        self._failures = settlement.failures

    def _attempt(self, requests: tuple[core.BucketRequest, ...]) -> tuple[core.Attempt, ...]:
        return tuple(core.Attempt(request, create_bucket(request.name)) for request in requests)


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
