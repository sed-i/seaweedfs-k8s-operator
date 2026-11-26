#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application.

This module is the imperative shell: it fetches facts from the outside world (Juju, Pebble, the
S3 endpoint, the environment), hands them to the functional core in `core.py`, and applies what
comes back. Decisions live in the core; keep them out of here.

Scaling is not supported: only the leader unit does anything (see `core.NotLeader`).
"""

import os
import socket
from time import sleep

import ops
from cosl.reconciler import observe_events, reconcilable_events_k8s
from ops.pebble import APIError, ExecError

import core
from utils import create_bucket, wait_for_s3

# Bucket creation is retried this many times after the first attempt, pausing in between.
_BUCKET_RETRIES = 3
_BUCKET_RETRY_DELAY = 1  # seconds


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # What went wrong with the buckets in this hook; read by collect-status.
        self._failures: tuple[str, ...] = ()
        framework.observe(self.on.seaweedfs_pebble_ready, self._on_pebble_ready)
        framework.observe(self.on.reconcile_action, self._on_reconcile_action)
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)
        # Creating a bucket is cheap and idempotent: reconcile on nearly every event.
        # `pebble-ready` has its own handler, which waits for the S3 endpoint first.
        observe_events(
            self, reconcilable_events_k8s - {ops.charm.PebbleReadyEvent}, self._on_reconcile_event
        )

    # Event handlers

    def _on_pebble_ready(self, _: ops.PebbleReadyEvent):
        """Configure and start the workload, then create the buckets once it is serving."""
        if not self.unit.is_leader():
            return

        self._configure_workload()
        wait_for_s3()  # the workload may still be starting after the replan
        self._reconcile_buckets()

        state = self._unit_state()
        if isinstance(state, core.BucketsFailing):
            # Error out so that Juju retries the hook.
            raise RuntimeError(f"Provisioning failed: {state.message}")

    def _on_reconcile_event(self, _: ops.EventBase):
        """Reconcile the buckets and relation data; observed on nearly every event."""
        if self.unit.is_leader():
            self._reconcile_buckets()

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Re-run the full reconcile logic, regardless of the triggering event."""
        if self.unit.is_leader() and self._can_connect():
            self._configure_workload()
            self._reconcile_buckets()

        state = self._unit_state()
        if not isinstance(state, core.Healthy):
            event.fail(state.message)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        state = self._unit_state()
        match state:
            case core.NotLeader() | core.BucketsFailing():
                event.add_status(ops.BlockedStatus(state.message))
            case core.WaitingForPebble():
                event.add_status(ops.WaitingStatus(state.message))
            case core.Healthy():
                event.add_status(ops.ActiveStatus())

    # Fetch

    def _can_connect(self) -> bool:
        return self.unit.get_container(core.CONTAINER_NAME).can_connect()

    def _fetch_proxy_env(self) -> core.ProxyEnv:
        return core.ProxyEnv(
            https=os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            http=os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            no_proxy=os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        )

    def _fetch_workload_version(self) -> core.WorkloadVersion:
        container = self.unit.get_container(core.CONTAINER_NAME)
        # `ChangeError` (the process could not start or run) and `TimeoutError` (`weed version`
        # took over 30s) are deliberately not caught. We want those to put the unit in error
        # state: it is fine for the charm to error out when pebble fails at such a simple
        # thing. Juju will retry the hook.
        try:
            output, _ = container.exec(["/usr/bin/weed", "version"], timeout=30).wait_output()
        except (APIError, ExecError):
            return core.UnknownVersion()
        return core.parse_workload_version(output)

    def _fetch_bucket_facts(self) -> core.BucketFacts:
        return core.BucketFacts(
            pebble_reachable=self._can_connect(),
            config_bucket=str(self.model.config["bucket"]),
            relations=tuple(
                core.RelationFact(id=relation.id, name=relation.name, active=relation.active)
                for relation in self.model.relations[core.RELATION_NAME]
            ),
            endpoint_host=socket.getfqdn(),
        )

    def _unit_state(self) -> core.UnitState:
        return core.unit_state(
            is_leader=self.unit.is_leader(),
            pebble_reachable=self._can_connect(),
            failures=self._failures,
        )

    # Apply

    def _configure_workload(self):
        """Push the config, add the pebble layer, replan, and publish the workload version."""
        plan = core.plan_workload(self._fetch_proxy_env())
        container = self.unit.get_container(core.CONTAINER_NAME)
        container.push(core.CONFIG_PATH, plan.config_text, make_dirs=True)
        container.add_layer(core.CONTAINER_NAME, plan.layer, combine=True)
        container.replan()
        self.unit.set_workload_version(self._fetch_workload_version().label)

    def _reconcile_buckets(self):
        """Create the buckets, retrying on failure; publish the data of those that exist."""
        requests = core.plan_buckets(self._fetch_bucket_facts())
        settlement = self._create_buckets(requests)
        for retry in range(1, _BUCKET_RETRIES + 1):
            if not settlement.failures:
                break
            self.unit.status = ops.MaintenanceStatus(
                f"Retrying bucket creation ({retry}/{_BUCKET_RETRIES})"
            )
            sleep(_BUCKET_RETRY_DELAY)
            settlement = self._create_buckets(requests)

        relations = {
            relation.id: relation for relation in self.model.relations[core.RELATION_NAME]
        }
        for bucket in settlement.publications:
            relations[bucket.relation_id].data[self.app].update(bucket.data)
        self._failures = settlement.failures

    def _create_buckets(self, requests: tuple[core.BucketRequest, ...]) -> core.Settlement:
        attempts: list[core.Attempt] = []
        for request in requests:
            response: core.BucketResponse
            try:
                response = core.HttpReply(create_bucket(request.name).status)
            except OSError as e:
                response = core.NoReply(str(e))
            attempts.append(core.Attempt(request, response))
        return core.settle(tuple(attempts))


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
