#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application."""

import hashlib
import logging
import os
import re
import socket
from typing import Optional

import ops
from cosl.reconciler import observe_events, reconcilable_events_k8s
from ops.pebble import APIError, Layer

from config import Config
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

    container_name = "seaweedfs"
    _storage_path = "/data"
    _config_path = "/config/s3.json"

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        # Why bucket reconciliation failed in this hook (None: it did not); read by collect-status.
        self._provision_error: Optional[str] = None
        framework.observe(self.on.seaweedfs_pebble_ready, self._on_pebble_ready)
        framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        framework.observe(self.on.reconcile_action, self._on_reconcile_action)
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)
        observe_events(self, _RECONCILED_EVENTS, self._on_reconcile_event)

    # Event handlers

    def _on_pebble_ready(self, _: ops.PebbleReadyEvent):
        """Configure and start the workload, then create the buckets once it is serving."""
        self._update_workload()
        self._update_workload_version()
        if self.unit.is_leader():
            # The workload may still be starting after the replan, and the reconciler does not
            # wait. If this times out, bucket creation below records the connection error.
            wait_for_s3()
        self._reconcile_buckets()
        if self._provision_error:
            # Error out so that Juju retries the hook.
            raise RuntimeError(f"Provisioning failed: {self._provision_error}")

    def _on_upgrade_charm(self, _: ops.UpgradeCharmEvent):
        """Refresh the workload version, if the workload is reachable."""
        if self._can_connect():
            self._update_workload_version()

    def _on_reconcile_event(self, _: ops.EventBase):
        """Reconcile the buckets and relation data; observed on nearly every event."""
        self._reconcile_buckets()

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Re-run the full reconcile logic, regardless of the triggering event."""
        if not self._can_connect():
            event.fail("Cannot connect to the workload container; try again later.")
            return
        self.reconcile()
        if self._provision_error:
            event.fail(self._provision_error)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        if not self._can_connect():
            event.add_status(ops.WaitingStatus("Waiting for Pebble"))
        if self._provision_error:
            event.add_status(ops.MaintenanceStatus(self._provision_error))
        event.add_status(ops.ActiveStatus())

    def reconcile(self):
        """Recreate the world."""
        if not self._can_connect():
            return

        self._update_workload()
        self._update_workload_version()
        self._reconcile_buckets()

    # Helpers

    def _can_connect(self) -> bool:
        return self.unit.get_container(self.container_name).can_connect()

    def _update_workload(self):
        """Push the workload config, add the pebble layer and replan."""
        container = self.unit.get_container(self.container_name)
        config = Config().build()
        config_hash = hashlib.sha512(config.encode()).hexdigest()

        container.push(self._config_path, config, make_dirs=True)
        container.add_layer(
            self.container_name, self._pebble_layer(config_hash), combine=True
        )
        container.replan()

    def _update_workload_version(self):
        self.unit.set_workload_version(self._seaweedfs_version or "")

    def _reconcile_buckets(self):
        """Create all buckets and publish relation data (leader only).

        Cheap and idempotent, so it runs on every observed event. Stops at the first failure and
        records it in `_provision_error` for collect-status.
        """
        self._provision_error = None
        if not self.unit.is_leader() or not self._can_connect():
            return

        # Create bucket for config option
        if not self.try_create_bucket(self.model.config["bucket"]):
            return

        # Create bucket per relation
        for relation in self.model.relations["s3-credentials"]:
            if not relation.active:  # relation-broken: still listed, but going away
                continue

            bucket_name = f"{relation.name}-{relation.id}"
            if not self.try_create_bucket(bucket_name):
                return

            relation.data[self.app].update({
                "endpoint": f"http://{socket.getfqdn()}:8333",
                "access-key": "placeholder",
                "secret-key": "placeholder",
                "bucket": bucket_name,
            })

    def try_create_bucket(self, bucket_name: str) -> bool:
        """Create a bucket, returning True on success (or if it already exists).

        Returns False and records the reason in `_provision_error` otherwise.
        """
        try:
            response = create_bucket(bucket_name)
        except ConnectionError as e:
            self._provision_error = f"S3 endpoint unreachable: {e}"
            return False

        if not (
            200 <= response.status < 300 or  # success
            response.status == 409  # conflict: already exists
        ):
            self._provision_error = f"Cannot create bucket {bucket_name!r}: HTTP {response.status}"
            return False
        return True

    def _pebble_layer(self, sentinel: str) -> Layer:
        """Construct the Pebble layer information.

        Args:
            sentinel: A value indicative of a change that should prompt a replan.
        """
        layer = Layer(
            {
                "summary": "seaweedfs-k8s layer",
                "description": "seaweedfs-k8s layer",
                "services": {
                    self.container_name: {
                        "override": "replace",
                        "summary": "seaweedfs-k8s service",
                        "command": (
                            "/usr/bin/weed server -filer -filer.maxMB=64 "
                            f"-dir={self._storage_path} "
                            f"-s3 -s3.config={self._config_path} "
                            "-ip.bind=0.0.0.0 "
                            "-master.electionTimeout 1s "
                            "-master.volumeSizeLimitMB=1024 "
                            "-volume.max=0"
                        ),
                        "startup": "enabled",
                        "environment": {
                            "_config_hash": sentinel,  # Restarts the service via pebble replan
                            "https_proxy": os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
                            "http_proxy": os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
                            "no_proxy": os.environ.get("JUJU_CHARM_NO_PROXY", ""),
                            "WEED_MASTER_VOLUME_GROWTH_COPY_OTHER": "1",
                            "WEED_MASTER_VOLUME_GROWTH_COPY_1": "1",
                            "WEED_MASTER_VOLUME_GROWTH_COPY_2": "1",
                            "WEED_MASTER_VOLUME_GROWTH_COPY_3": "1",
                        },
                    },
                },
                "checks": {
                    "s3-online": {
                        "override": "replace",
                        "level": "ready",
                        "threshold": 1,  # we do not want to miss a potential "recovered" event!
                        "http": {
                            "url": "http://localhost:8333",
                        },
                    },
                },
            }
        )

        return layer

    @property
    def _seaweedfs_version(self) -> Optional[str]:
        """Returns the workload version."""
        try:
            container = self.unit.get_container(self.container_name)
            version_output, _ = container.exec(
                ["/usr/bin/weed", "version"], timeout=30
            ).wait_output()
        except APIError:
            return None

        # Output looks like this:
        # version 30GB 3.97 76452ab59 linux amd64
        result = re.search(r"version.*\s(\d+\.\d+\.?\d*)", version_output)
        if result is None:
            return result
        return result.group(1)


if __name__ == "__main__":  # pragma: nocover
    ops.main(SeaweedfsK8S)
