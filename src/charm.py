#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application.

This module is the imperative shell: it fetches facts from the outside world (Juju, Pebble, the
S3 endpoint, the environment), hands them to the functional core in `core.py`, and applies what
comes back. Decisions live in the core; keep them out of here.
"""

import logging
import os
import socket
from typing import Dict, Tuple

import ops
from cosl.reconciler import observe_events, reconcilable_events_k8s
from ops.pebble import APIError, ExecError

import core
from utils import create_bucket, wait_for_s3

logger = logging.getLogger(__name__)


# Events on which the buckets are reconciled: what cosl suggests for k8s charms, except
# `pebble-ready` (its handler waits for the S3 endpoint first), plus `upgrade-charm` (so that the
# status is recomputed after an upgrade too).
_RECONCILED_EVENTS = (reconcilable_events_k8s - {ops.charm.PebbleReadyEvent}) | {
    ops.charm.UpgradeCharmEvent
}


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # What went wrong with the buckets in this hook; read by collect-status.
        self._failures: Tuple[str, ...] = ()
        framework.observe(self.on.seaweedfs_pebble_ready, self._on_pebble_ready)
        framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        framework.observe(self.on.reconcile_action, self._on_reconcile_action)
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)
        observe_events(self, _RECONCILED_EVENTS, self._on_reconcile_event)

    # Event handlers

    def _on_pebble_ready(self, _: ops.PebbleReadyEvent):
        """Configure and start the workload, then create the buckets once it is serving."""
        self._apply_workload(core.plan_workload(self._fetch_proxy_env()))
        self._apply_workload_version(core.parse_workload_version(self._fetch_version_probe()))

        requests = core.plan_buckets(self._fetch_bucket_facts())
        if requests:
            # The workload may still be starting after the replan; the reconciler does not wait.
            wait_for_s3()
        self._settle_buckets(requests)

        verdict = core.pebble_ready_verdict(self._failures)
        if isinstance(verdict, core.RetryHook):
            # Error out so that Juju retries the hook.
            raise RuntimeError(verdict.reason)

    def _on_upgrade_charm(self, _: ops.UpgradeCharmEvent):
        """Refresh the workload version, if the workload is reachable."""
        if self._can_connect():
            self._apply_workload_version(core.parse_workload_version(self._fetch_version_probe()))

    def _on_reconcile_event(self, _: ops.EventBase):
        """Reconcile the buckets and relation data; observed on nearly every event."""
        self._settle_buckets(core.plan_buckets(self._fetch_bucket_facts()))

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Re-run the full reconcile logic, regardless of the triggering event."""
        self.reconcile()
        state = self._unit_state()
        if not isinstance(state, core.Healthy):
            event.fail(state.message)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        state = self._unit_state()
        if isinstance(state, core.WaitingForPebble):
            event.add_status(ops.WaitingStatus(state.message))
        elif isinstance(state, core.BucketsFailing):
            event.add_status(ops.MaintenanceStatus(state.message))
        else:
            event.add_status(ops.ActiveStatus())

    def reconcile(self):
        """Recreate the world."""
        if not self._can_connect():
            return

        self._apply_workload(core.plan_workload(self._fetch_proxy_env()))
        self._apply_workload_version(core.parse_workload_version(self._fetch_version_probe()))
        self._settle_buckets(core.plan_buckets(self._fetch_bucket_facts()))

    # Fetch

    def _can_connect(self) -> bool:
        return self.unit.get_container(core.CONTAINER_NAME).can_connect()

    def _fetch_proxy_env(self) -> core.ProxyEnv:
        return core.ProxyEnv(
            https=os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            http=os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            no_proxy=os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        )

    def _fetch_version_probe(self) -> core.VersionProbe:
        container = self.unit.get_container(core.CONTAINER_NAME)
        # `ChangeError` (the process could not start or run) and `TimeoutError` (`weed version`
        # took over 30s) are deliberately not caught. We want those to put the unit in error
        # state: it is fine for the charm to error out when pebble fails at such a simple
        # thing. Juju will retry the hook.
        try:
            version_output, _ = container.exec(
                ["/usr/bin/weed", "version"], timeout=30
            ).wait_output()
        except (APIError, ExecError):
            return core.VersionUnavailable()
        return core.VersionOutput(version_output)

    def _fetch_bucket_facts(self) -> core.BucketFacts:
        return core.BucketFacts(
            is_leader=self.unit.is_leader(),
            pebble_reachable=self._can_connect(),
            config_bucket=str(self.model.config["bucket"]),
            relations=tuple(
                core.RelationFact(id=relation.id, name=relation.name, active=relation.active)
                for relation in self.model.relations[core.RELATION_NAME]
            ),
            endpoint_host=socket.getfqdn(),
        )

    def _unit_state(self) -> core.UnitState:
        return core.unit_state(pebble_reachable=self._can_connect(), failures=self._failures)

    # Apply

    def _apply_workload(self, plan: core.WorkloadPlan):
        container = self.unit.get_container(core.CONTAINER_NAME)
        container.push(plan.config_path, plan.config_text, make_dirs=True)
        container.add_layer(plan.layer_label, plan.layer, combine=True)
        container.replan()

    def _apply_workload_version(self, version: core.WorkloadVersion):
        self.unit.set_workload_version(version.label)

    def _settle_buckets(self, requests: Tuple[core.BucketRequest, ...]):
        """Create the requested buckets, publish the relation data of those that exist."""
        settlement = core.settle(tuple(self._attempt_bucket(request) for request in requests))

        relations_by_id = {
            relation.id: relation for relation in self.model.relations[core.RELATION_NAME]
        }
        for publication in settlement.publications:
            data: Dict[str, str] = dict(publication.data)
            relations_by_id[publication.relation_id].data[self.app].update(data)
        self._failures = settlement.failures

    def _attempt_bucket(self, request: core.BucketRequest) -> core.Attempt:
        try:
            response = create_bucket(request.name)
        except ConnectionError as e:
            return core.Attempt(request, core.NoReply(str(e)))
        return core.Attempt(request, core.HttpReply(response.status))


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
