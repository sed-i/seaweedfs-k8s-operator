#!/usr/bin/env python3
# Copyright 2025 him
# See LICENSE file for licensing details.

"""Charm the application.

This module is the imperative shell: it fetches facts from the outside world (Juju, Pebble, the
S3 endpoint, the environment), hands them to the functional core in `core.py`, and applies what
comes back. Decisions live in the core; keep them out of here.

Every unit runs the workload; the master runs on pod 0 (see `core.Topology`). Only the leader
reconciles the buckets and the relation data. A unit that is removed moves its volumes to the
units that stay first (see `core.plan_departure`).
"""

import json
import logging
import os
import socket
from functools import cached_property
from time import sleep
from typing import NoReturn, assert_never

import ops
from charms.data_platform_libs.v0.s3 import S3Provider
from cosl.reconciler import all_events, observe_events
from ops.jujucontext import JujuContext

import core
from config import Config
from utils import create_bucket, probe_s3, wait_for_s3

logger = logging.getLogger(__name__)

# Every event that Juju can send to the charm: all the hook events, and the actions.
OBSERVED_EVENTS = {*all_events, ops.ActionEvent}


class EvacuationError(Exception):
    """The volumes of a unit that is removed could not be moved.

    The hook fails, so that Juju keeps the unit and its storage, and retries it with the model's
    default `automatically-retry-hooks=true`; with that disabled, an admin has to `juju resolve`.
    """


class _S3Publisher(S3Provider):
    """The s3 lib's provider, for its databag writer only: without the observer it would add.

    The charm reconciles the relation data itself, on every event that may change it (see
    `SeaweedFSK8S.dispatcher`). The lib's `relation_changed` observer would only write a `data`
    bookkeeping key into our databag and emit `credentials_requested`, which nothing observes;
    this charm intentionally avoids avoidable observers, towards ops-free charm libraries.

    This bypasses `S3Provider.__init__` and relies on `update_connection_info` using only
    `local_unit` (the leadership check), `charm.model` and `local_app` (the relation lookup and
    write) and `relation_name`. The attributes are set below as the lib does. Re-check this when
    fetching a newer lib; the relation data contract test catches a change in the keys written.
    """

    def __init__(self, charm: ops.CharmBase, relation_name: str):
        # Skip `S3Provider.__init__`, which registers the observer: initialize the `ops.Object`,
        # then set the state `update_connection_info` reads, as the lib does.
        super(S3Provider, self).__init__(charm, relation_name)
        self.charm = charm
        self.local_app = charm.model.app
        self.local_unit = charm.unit
        self.relation_name = relation_name


class SeaweedfsK8S(ops.CharmBase):
    """Charm the application."""

    _stored = ops.StoredState()

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self._stored.set_default(workload_failure=None)
        # Fetched once, so that every decision in this hook is made on the same facts.
        self._unit_facts = self._fetch_unit_facts()
        # What this hook came to; read by `_update_unit_status`. Until a reconcile has attempted
        # something, nothing new is known, so the status is left as it was.
        self._outcome: core.HookOutcome = core.NotAssessed()
        observe_events(self, OBSERVED_EVENTS, self.dispatcher)

    # Dispatch

    def dispatcher(self, event: ops.EventBase):
        """Run the action or hook for this event, then show what is known about the unit."""
        context = JujuContext.from_environ()
        match context:
            case JujuContext(action_name="reconcile"):
                assert isinstance(event, ops.ActionEvent)
                self._on_reconcile_action(event)
            case JujuContext(action_name="shell"):
                assert isinstance(event, ops.ActionEvent)
                self._on_shell_action(event)
            case _:
                match core.action_for_hook(context.hook_name):
                    case core.ReconcileAll() | core.ReconcileBuckets() as scope:
                        self._reconcile(scope)
                    case core.Depart():
                        self._on_data_storage_detaching()
                    case core.IgnoreHook():
                        pass
                    case other:
                        assert_never(other)

        self._update_unit_status()

    # Event handlers

    def _on_reconcile_action(self, event: ops.ActionEvent):
        """Reconcile everything, regardless of the triggering event."""
        self._reconcile(core.ReconcileAll())

        match core.action_result(self._unit_state(), self._outcome):
            case core.ReportBuckets(buckets=buckets):
                event.set_results({"buckets": ", ".join(buckets)})
            case core.FailAction(message=message):
                event.fail(message)
            case core.NothingToReport():
                pass
            case other:
                assert_never(other)

    def _on_shell_action(self, event: ops.ActionEvent):
        """Run `weed shell` commands in the workload container, and return what they printed."""
        gated = core.gate(self._unit_facts)
        if not isinstance(gated, core.Ready):
            event.fail(gated.message)
            return

        request = core.plan_shell(str(event.params["command"]), self._topology)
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
                list(request.argv), stdin=request.stdin, timeout=request.timeout
            ).wait_output()
        except ops.pebble.TimeoutError as e:
            logger.warning("weed shell timed out after %ss: %s", request.timeout, e)
            self._log_shell_timeout_hint(request)
            return core.ShellFailed(str(e))
        except ops.pebble.Error as e:
            logger.warning("weed shell failed: %s", e)
            return core.ShellFailed(str(e))
        return core.ShellRan(stdout, stderr or "")

    def _log_shell_timeout_hint(self, request: core.ShellRequest):
        """Tell the admin how to run the timed-out commands with the shell action."""
        logger.warning(
            "To run the timed-out commands by hand, use the shell action: "
            "juju run %s shell command='%s'; the shell action has a %ss timeout, "
            "so use a narrower command if it runs long",
            self.unit.name,
            json.dumps(request.stdin),
            core.SHELL_TIMEOUT,
        )

    def _on_data_storage_detaching(self):
        """Move the volumes of the unit to the units that stay, then leave the cluster."""
        match self._plan_departure():
            case core.NothingToEvacuate():
                pass
            case core.UnitStays() as unsupported:
                self._fail_evacuation(unsupported.message)
            case core.WaitingForPebble() as waiting:
                self._fail_evacuation(waiting.message)
            case core.Evacuate() as evacuate:
                self._evacuate(evacuate)
            case core.Leave() as leave:
                self._leave(leave)
            case other:
                assert_never(other)

    def _plan_departure(self) -> core.DeparturePlan:
        head = core.plan_departure_head(
            self._unit_facts.planned_units, self._topology, self._unit_facts.pebble
        )
        if not isinstance(head, core.NeedsStorage):
            return head
        facts = core.DepartureFacts(
            remaining_units=self._unit_facts.planned_units,
            storage=self._fetch_storage(),
        )
        return core.plan_departure(facts, self._topology)

    def _fetch_storage(self) -> core.Storage:
        if isinstance(self._unit_facts.pebble, core.WaitingForPebble):
            return core.UnknownStorage()
        return self._fetch_storage_files()

    def _fetch_storage_files(self) -> core.StorageFiles:
        return core.StorageFiles(
            volumes=bool(
                self._container.list_files(core.STORAGE_PATH, pattern=core.VOLUME_FILES)
            ),
            ec_shards=bool(
                self._container.list_files(core.STORAGE_PATH, pattern=core.EC_SHARD_FILES)
            ),
        )

    def _evacuate(self, evacuate: core.Evacuate):
        # Stays shown until the unit is gone: nothing later in this hook knows better.
        self.unit.status = ops.MaintenanceStatus(evacuate.message)
        # Only stderr decides whether the session failed; what the commands print on stdout about
        # skipped or failed moves is informational. The checks below catch what was left behind.
        match core.judge_session(self._run_shell(evacuate.request)):
            case core.SessionFailed() as failed:
                self._fail_evacuation(evacuate.failure(failed))
            case core.SessionDone():
                pass
            case other:
                assert_never(other)
        files = self._fetch_storage_files()
        # An EC shard has no copy elsewhere: one left on the unit is lost with it. The evacuation
        # moves the shards like the volumes; the hint tells the admin how to move or remove what
        # it could not.
        match core.judge_ec_shards(files):
            case core.EcShardsRemain() as remain:
                logger.error(remain.hint)
                self._fail_evacuation(remain.message)
            case core.NoEcShards():
                pass
            case other:
                assert_never(other)
        if files.volumes:
            # Left behind: volumes that a unit that stays already has a copy of, or that failed
            # to move. Only the former may stay.
            check = self._run_shell(core.plan_copies_check(self._topology))
            match core.judge_copies(check, self._topology, evacuate.remaining_units):
                case core.AllCopied():
                    pass
                case core.SessionFailed() as failed:
                    self._fail_evacuation(evacuate.failure(failed))
                case core.Stranded() | core.Unlisted() as stranded:
                    self._fail_evacuation(stranded.message)
                case other:
                    assert_never(other)
        self._leave(core.plan_leave(self._topology))

    def _leave(self, leave: core.Leave):
        match core.judge_session(self._run_shell(leave.request)):
            case core.SessionFailed() as failed:
                # No volume is at stake: this only keeps new ones off the unit until its pod is
                # gone.
                logger.warning(leave.failure(failed))
            case core.SessionDone():
                pass
            case other:
                assert_never(other)

    def _fail_evacuation(self, message: str) -> NoReturn:
        logger.error(message)
        raise EvacuationError(message)

    # Fetch

    @property
    def _container(self) -> ops.Container:
        return self.unit.get_container(core.CONTAINER_NAME)

    @cached_property
    def _topology(self) -> core.Topology:
        # Looking up the host name takes a while: only in the hooks that need it, and once.
        return core.topology(socket.getfqdn(), self.app.name)

    def _fetch_unit_facts(self) -> core.UnitFacts:
        return core.UnitFacts(
            leadership=core.Leader() if self.unit.is_leader() else core.NotLeader(),
            pebble=core.Connected() if self._container.can_connect() else core.WaitingForPebble(),
            planned_units=self.app.planned_units(),
            copies=int(self.config["copies"]),
        )

    def _fetch_proxy_env(self) -> core.ProxyEnv:
        return core.ProxyEnv(
            https=os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            http=os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            no_proxy=os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        )

    def _fetch_workload_version(self) -> core.WorkloadVersion:
        try:
            output, _ = self._container.exec([core.WEED_PATH, "version"], timeout=30).wait_output()
        except ops.pebble.Error as e:
            # The version is only a label: do not let it stop the reconcile.
            logger.warning("Cannot read the workload version: %s", e)
            return core.UnknownVersion()
        return core.parse_workload_version(output)

    def _fetch_bucket_facts(self, relations: list[ops.Relation]) -> core.BucketFacts:
        # Looking up the host name takes a while; do it only if there is a relation to tell it to.
        host = self._topology.master_host if relations else ""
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
                    published_bucket=self._fetch_published_bucket(relation),
                )
                for relation in relations
            ),
        )

    def _fetch_requested_bucket(self, relation: ops.Relation) -> str:
        # Of a relation that is going away, the data of the other side may already be gone.
        if not relation.active or relation.app is None:
            return ""
        return relation.data[relation.app].get(core.S3_BUCKET_KEY, "")

    def _fetch_published_bucket(self, relation: ops.Relation) -> str:
        # What the relation data tells the requirer now, if anything.
        if not relation.active:
            return ""
        return relation.data[self.app].get(core.S3_BUCKET_KEY, "")

    def _unit_state(self) -> core.UnitState:
        return core.unit_state(
            self._unit_facts, self._outcome, self._stored.workload_failure
        )

    # Apply

    def _reconcile(self, scope: core.Scope):
        match core.gate(self._unit_facts):
            case core.Ready(owns_buckets=owns_buckets):
                self._reconcile_ready(scope, owns_buckets)
            case core.WaitingForPebble():
                pass
            case other:
                assert_never(other)

    def _reconcile_ready(self, scope: core.Scope, owns_buckets: bool):
        match scope:
            case core.ReconcileAll():
                answer = self._configure_workload()
            case core.ReconcileBuckets():
                # The workload was not touched, so there is nothing to wait for: one look.
                answer = probe_s3()
            case other:
                assert_never(other)

        match core.ready_step(owns_buckets, answer):
            case core.AttemptBuckets(answer=answer):
                settlement = self._reconcile_buckets(answer)
                self._outcome = core.after_settling(answer, settlement)
            case core.JudgeServing(answer=answer):
                self._outcome = core.judge_serving(answer)
            case core.WorkloadFailed() as failed:
                self._outcome = failed
            case other:
                assert_never(other)

    def _configure_workload(self) -> core.S3Response | core.WorkloadFailed:
        """Apply the workload step: configure it, or keep it as the copies option says."""
        step = core.plan_workload(
            self._fetch_proxy_env(),
            self._topology,
            self._unit_facts.copies,
            Config().build(),
        )
        match step:
            case core.WorkloadPlan() as plan:
                return self._apply_workload(plan)
            case core.KeepWorkload():
                # The workload is untouched; reconcile the buckets from what it answers now.
                return probe_s3()
            case other:
                assert_never(other)

    def _apply_workload(self, plan: core.WorkloadPlan) -> core.S3Response | core.WorkloadFailed:
        """Push the config, add the pebble layer, replan, and wait until S3 answers."""
        self._container.push(core.CONFIG_PATH, plan.config_text, make_dirs=True)
        self._container.add_layer(core.CONTAINER_NAME, plan.layer_json, combine=True)
        try:
            self._container.replan()
        except ops.pebble.ChangeError as e:
            logger.warning("The workload failed to start: %s", e)
            failure = core.workload_failure(e.err)
            self._stored.workload_failure = failure.reason
            return failure
        if self._stored.workload_failure is not None:
            self._stored.workload_failure = None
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
        for ignored in plan.ignored:
            logger.warning(ignored.message)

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
        """Write the relation data of a bucket that exists, in one databag write."""
        relation_id, credentials = publication.relation_id, publication.credentials
        # The s3 lib returns silently if this unit is no longer the leader; say so before the
        # skip, so that the missing data has a trace even though the hook ends.
        if not self.unit.is_leader():
            logger.warning(
                "Not writing the relation data for relation %s: this unit is no longer the "
                "leader; the next leader writes it",
                relation_id,
            )
            return
        # One call for all four keys: the lib's setters would each repeat the leadership check
        # and the relation lookup.
        self._s3.update_connection_info(relation_id, core.relation_data(credentials))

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
        # The gateway the requirers use makes the bucket: no reliance on the filers' metadata sync
        # from the pod of the leader. The workload of this unit is still what is waited for.
        return tuple(
            core.Attempt(request, create_bucket(request.name, host=self._topology.master_host))
            for request in requests
        )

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
