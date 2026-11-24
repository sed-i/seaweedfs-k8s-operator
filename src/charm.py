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
from ops.pebble import APIError, Layer

from config import Config
from utils import create_bucket, wait_for_s3

logger = logging.getLogger(__name__)


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    container_name = "seaweedfs"
    _storage_path = "/data"
    _config_path = "/config/s3.json"

    # Push status: outcome of the last provisioning attempt per artifact (error key -> reason).
    # Lost on charm upgrade, so `upgrade-charm` recalculates it.
    _stored = ops.StoredState()

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self._stored.set_default(provision_errors={})
        framework.observe(self.on.seaweedfs_pebble_ready, self._on_pebble_ready)
        framework.observe(
            self.on.seaweedfs_pebble_check_recovered, self._on_check_recovered
        )
        framework.observe(self.on.config_changed, self._on_config_changed)
        framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        framework.observe(
            self.on["s3-credentials"].relation_created, self._on_s3_relation_created
        )
        framework.observe(
            self.on["s3-credentials"].relation_broken, self._on_s3_relation_broken
        )
        framework.observe(self.on.reconcile_action, self._on_reconcile_action)
        framework.observe(self.on.collect_unit_status, self._on_collect_unit_status)

    # Event handlers

    def _on_pebble_ready(self, _: ops.PebbleReadyEvent):
        """Configure and start the workload; publish what depends on it."""
        self._update_workload()
        self._update_workload_version()
        if not self._provision():
            # Error out so that Juju retries the hook: the workload may just be slow to start.
            raise RuntimeError("Provisioning failed: the S3 endpoint is not reachable")

    def _on_check_recovered(self, _: ops.PebbleCheckRecoveredEvent):
        """Create buckets and relation data once the S3 endpoint is back online."""
        self._provision()

    def _on_config_changed(self, _: ops.ConfigChangedEvent):
        """Create the bucket named by the config option."""
        if self.unit.is_leader() and self._can_connect():
            self.try_create_bucket(self.model.config["bucket"], "config-bucket")

    def _on_upgrade_charm(self, _: ops.UpgradeCharmEvent):
        """Recalculate what the upgrade wiped: the workload version and the stored status."""
        if self._can_connect():
            self._update_workload_version()
            self._provision()

    def _on_s3_relation_created(self, event: ops.RelationCreatedEvent):
        """Create a bucket for the new relation and publish its credentials."""
        if self.unit.is_leader() and self._can_connect():
            self._provision_relation(event.relation)

    def _on_s3_relation_broken(self, event: ops.RelationBrokenEvent):
        """Forget the provisioning error of the departed relation."""
        self._stored.provision_errors.pop(f"relation-{event.relation.id}", None)

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Re-run the full reconcile logic, regardless of the triggering event."""
        if not self._can_connect():
            event.fail("Cannot connect to the workload container; try again later.")
            return
        self.reconcile()
        if error := self._provision_error_message():
            event.fail(error)

    def _on_collect_unit_status(self, event: ops.CollectStatusEvent):
        """Compute the unit status from current state."""
        if not self._can_connect():
            event.add_status(ops.WaitingStatus("Waiting for Pebble"))
        if error := self._provision_error_message():
            event.add_status(ops.MaintenanceStatus(error))
        event.add_status(ops.ActiveStatus())

    def reconcile(self):
        """Recreate the world."""
        if not self._can_connect():
            return

        self._update_workload()
        self._update_workload_version()
        self._provision()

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

    def _provision_error_message(self) -> Optional[str]:
        """Return the stored provisioning errors as one message, or None if there are none."""
        errors = self._stored.provision_errors
        if not errors:
            return None
        return "; ".join(errors[key] for key in sorted(errors))

    def _provision(self) -> bool:
        """Create all buckets and publish relation data (leader only).

        Waits for the S3 endpoint first, since the workload may still be starting after a replan.
        Recomputes the stored provisioning errors from scratch.
        Returns False if the S3 endpoint could not be reached.
        """
        self._stored.provision_errors = {}
        if not self.unit.is_leader():
            return True

        if not wait_for_s3():
            self._stored.provision_errors["s3-endpoint"] = "Waiting for the S3 endpoint"
            return False

        # Create bucket for config option
        if not self.try_create_bucket(self.model.config["bucket"], "config-bucket"):
            return False

        # Create bucket per relation
        for relation in self.model.relations.get("s3-credentials", []):
            if not self._provision_relation(relation):
                return False
        return True

    def _provision_relation(self, relation: ops.Relation) -> bool:
        """Create the bucket for a relation and publish its data."""
        bucket_name = f"{relation.name}-{relation.id}"
        if not self.try_create_bucket(bucket_name, f"relation-{relation.id}"):
            return False

        relation.data[self.app].update({
            "endpoint": f"http://{socket.getfqdn()}:8333",
            "access-key": "placeholder",
            "secret-key": "placeholder",
            "bucket": bucket_name,
        })
        return True

    def try_create_bucket(self, bucket_name: str, error_key: str) -> bool:
        """Create a bucket, returning True on success.

        Records the outcome in the stored provisioning errors under `error_key`:
        the reason on connection failure, nothing on success.
        """
        try:
            response = create_bucket(bucket_name)
        except ConnectionError as e:
            self._stored.provision_errors[error_key] = str(e)
            return False
        # A successful call proves the endpoint is up.
        self._stored.provision_errors.pop("s3-endpoint", None)
        self._stored.provision_errors.pop(error_key, None)

        assert (
            200 <= response.status < 300 or  # success
            response.status == 409  # conflict: already exists
        )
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
