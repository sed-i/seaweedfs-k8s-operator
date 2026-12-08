"""Functional core of the SeaweedFS charm.

Pure decisions only: no I/O, no `ops` objects, no mutation of inputs. The charm (`charm.py`) is the
imperative shell: it fetches facts into the plain data types below, calls these functions, and
applies the results.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, assert_never

CONTAINER_NAME = "seaweedfs"
RELATION_NAME = "s3-credentials"
STORAGE_PATH = "/data"
CONFIG_PATH = "/config/s3.json"
S3_PORT = 8333
WEED_PATH = "/usr/bin/weed"
# The ports `weed server` listens on by default; the layer does not override them.
MASTER_PORT = 9333
FILER_PORT = 8888
VOLUME_PORT = 8080

# Each bucket is a collection of its own, and a collection needs a volume before its first write.
# With `-volume.max=0`, weed 4 counts how many volumes of `-master.volumeSizeLimitMB` fit in the
# free space of the disk: on a 1 GiB storage that is one volume, and the second bucket cannot be
# written to ("We encountered an internal error"). Weed 3 left room to grow. Volumes are not
# preallocated, so a count that the disk will never reach costs nothing: the storage is what
# limits the data, as weed marks the volumes read-only when the disk is nearly full.
MAX_VOLUME_COUNT = 10000

# Bucket creation is retried this many times after the first attempt, pausing in between.
BUCKET_RETRIES = 3
BUCKET_RETRY_DELAY = 1.0  # seconds

# ---------------------------------------------------------------------------------------------
# Unit facts and the gate
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Leader:
    """This unit is the leader."""


@dataclass(frozen=True)
class NotLeader:
    """This unit is not the leader: the buckets and the relation data are not its to reconcile."""


Leadership = Leader | NotLeader


@dataclass(frozen=True)
class Connected:
    """The workload container is reachable."""


@dataclass(frozen=True)
class WaitingForPebble:
    """The workload container is not reachable."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "Waiting for Pebble"


PebbleConnection = Connected | WaitingForPebble


@dataclass(frozen=True)
class UnitFacts:
    """What is known about the unit in this hook, whatever the event."""

    leadership: Leadership
    pebble: PebbleConnection
    planned_units: int  # planned units, pending included: the copies fit is goal-state
    copies: int  # the copies config option, as set


@dataclass(frozen=True)
class Ready:
    """The unit can act: its container is reachable.

    Only the leader owns the buckets and the relation data, as only it may write the application
    data.
    """

    owns_buckets: bool


def gate(unit: UnitFacts) -> WaitingForPebble | Ready:
    """Return whether the unit can act in this hook, whatever the event, and if not, why not."""
    if isinstance(unit.pebble, WaitingForPebble):
        return unit.pebble
    return Ready(owns_buckets=isinstance(unit.leadership, Leader))


@dataclass(frozen=True)
class ReconcileAll:
    """Configure and start the workload, wait until it serves, then reconcile the buckets.

    For the hooks after which the workload may be missing or out of date. It overrides what an
    admin did to the workload by hand (stopping a service, editing the config file).
    """


@dataclass(frozen=True)
class ReconcileBuckets:
    """Probe the S3 endpoint once, then reconcile the buckets if the unit owns them.

    The workload is left alone.
    """


Scope = ReconcileAll | ReconcileBuckets


@dataclass(frozen=True)
class Depart:
    """The unit is removed with its storage: move its volumes, then leave the cluster."""


@dataclass(frozen=True)
class IgnoreHook:
    """The hook learns nothing and changes nothing the charm owns."""


HookAction = ReconcileAll | ReconcileBuckets | Depart | IgnoreHook


def action_for_hook(hook_name: str) -> HookAction:
    """Return what the charm does in a hook, from the name of the hook.

    The workload (config file, pebble layer, service) is restored only when it may be gone or out
    of date: the container restarted, a new leader, a new charm revision, or a config change
    (`copies` is in the layer of the master). On every other hook it is left as it is, so that
    what an admin does to it by hand while troubleshooting is not reverted at the next
    `update-status`. A layer that did not change restarts nothing. A leader can lose its lease
    while this hook runs; the relation-data write then returns without writing (the s3 lib checks
    leadership and does not raise), so the next leader's `leader-elected` writes it. The work is
    idempotent.

    The buckets and relation data are cheap and idempotent: they are reconciled on the hooks that
    may change them, and periodically. A unit that joins or leaves (`cluster`, a peer relation
    without data) changes whether the copies fit, which the status shows.

    Actions are handled by the shell before this table.
    """
    match hook_name:
        case (
            "leader-elected"
            | "upgrade-charm"
            | "config-changed"
            | "seaweedfs-pebble-ready"
        ):
            return ReconcileAll()
        case (
            "update-status"
            | "seaweedfs-pebble-check-failed"
            | "seaweedfs-pebble-check-recovered"
            | "s3-credentials-relation-created"
            | "s3-credentials-relation-changed"
            | "s3-credentials-relation-broken"
            | "cluster-relation-joined"
            | "cluster-relation-departed"
        ):
            return ReconcileBuckets()
        case "data-storage-detaching":
            return Depart()
        case _:
            return IgnoreHook()


# ---------------------------------------------------------------------------------------------
# Topology: where the unit is in the cluster
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Topology:
    """Where the unit is in the cluster.

    Juju runs the units as the pods of a StatefulSet named after the application,
    `<app>-<ordinal>`, at `<pod>.<domain>` (the headless `<app>-endpoints` service). Pod 0 is
    there for as long as the application is, as a StatefulSet scales down from the highest
    ordinal: the master, and the S3 endpoint the relations get, are on it.
    """

    app_name: str
    ordinal: int
    domain: str  # what follows the pod name in the FQDN

    def pod_host(self, ordinal: int) -> str:
        """Return the FQDN of the pod of this ordinal."""
        return f"{self.app_name}-{ordinal}.{self.domain}"

    @property
    def host(self) -> str:
        """Return the FQDN of this unit: its `-ip`, the identity of its servers."""
        return self.pod_host(self.ordinal)

    @property
    def master_host(self) -> str:
        """Return the FQDN of the pod the master runs on."""
        return self.pod_host(0)

    @property
    def is_master(self) -> bool:
        """Return whether the master runs on this unit."""
        return self.ordinal == 0


def topology(fqdn: str, app_name: str) -> Topology:
    """Return where the unit is, from its FQDN: `<app>-<ordinal>.<domain>`."""
    pod, _, domain = fqdn.partition(".")
    return Topology(app_name, int(pod.removeprefix(f"{app_name}-")), domain)


# ---------------------------------------------------------------------------------------------
# Copies: how many units hold each volume
# ---------------------------------------------------------------------------------------------

MAX_COPIES = 3


@dataclass(frozen=True)
class CopiesOk:
    """The cluster can keep the copies the admin asks for."""


@dataclass(frozen=True)
class InvalidCopies:
    """The copies option is out of range.

    The master is left as it is, so that a typo never drops copies.
    """

    copies: int

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return f"Invalid copies {self.copies}: use 1, 2 or 3"


@dataclass(frozen=True)
class TooFewUnits:
    """More copies than planned units: the master still asks for them.

    The planned units include pending ones, so this is a goal-state warning: writes may fail
    until the units have joined.
    """

    copies: int
    planned_units: int

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return (
            f"copies={self.copies} needs {self.copies} units, the application is planned for "
            f"{self.planned_units}: writes may fail until the units join"
        )


def _is_valid_copies(copies: int) -> bool:
    return 1 <= copies <= MAX_COPIES


def check_copies(copies: int, planned_units: int) -> CopiesOk | InvalidCopies | TooFewUnits:
    """Return whether the plan can keep this many copies, with this many planned units.

    The planned units include pending ones, as `Application.planned_units` documents, so this is
    a goal-state, not what the cluster serves right now.
    """
    if not _is_valid_copies(copies):
        return InvalidCopies(copies)
    if copies > planned_units:
        return TooFewUnits(copies, planned_units)
    return CopiesOk()


def replication(copies: int) -> str:
    """Return the replication for this many copies, each on another server of the one rack.

    The units are in one rack (the charm sets no data center nor rack), so only the third digit,
    the extra copies on other servers of the same rack, can be satisfied.
    """
    return f"00{copies - 1}"


# ---------------------------------------------------------------------------------------------
# Workload: config file and pebble layer
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ProxyEnv:
    """Proxy settings of the charm's environment, to be passed on to the workload."""

    https: str
    http: str
    no_proxy: str


@dataclass(frozen=True)
class WorkloadPlan:
    """What to write to the workload container, before a replan."""

    config_text: str
    layer_json: str  # deep-sorted, so that an unchanged layer never restarts the workload


@dataclass(frozen=True)
class KeepWorkload:
    """Leave the running workload as it is, because the copies option is out of range.

    The master keeps running as it was, so a typo never drops copies. The buckets are still
    reconciled, from what the workload answers now.
    """

    copies: int


WorkloadStep = WorkloadPlan | KeepWorkload


def plan_workload(
    proxy: ProxyEnv, topology: Topology, copies: int, config_text: str
) -> WorkloadStep:
    """Return the workload step: configure it with this config, or keep it as it is.

    Only the master depends on `copies`, which it enforces on all the data: the other units get
    the same layer whatever the number.
    """
    if topology.is_master and not _is_valid_copies(copies):
        return KeepWorkload(copies)
    # Changing the config must restart the service: the hash goes into its environment.
    config_hash = hashlib.sha512(config_text.encode()).hexdigest()
    layer_json = json.dumps(_layer(config_hash, proxy, topology, copies), sort_keys=True)
    return WorkloadPlan(config_text=config_text, layer_json=layer_json)


def _command(topology: Topology, copies: int) -> str:
    """Return the command of the workload: the master is on pod 0, the others report to it."""
    flags = [
        "-filer",
        "-filer.maxMB=64",
        f"-dir={STORAGE_PATH}",
        "-s3",
        f"-s3.config={CONFIG_PATH}",
        f"-ip={topology.host}",
        "-ip.bind=0.0.0.0",
    ]
    if topology.is_master:
        flags += [
            f"-master.defaultReplication={replication(copies)}",
            "-master.electionTimeout 1s",
            "-master.volumeSizeLimitMB=1024",
        ]
    else:
        flags += ["-master=false", f"-master.peers={topology.master_host}:{MASTER_PORT}"]
    flags.append(f"-volume.max={MAX_VOLUME_COUNT}")
    return " ".join([f"{WEED_PATH} server", *flags])


def _maintenance_script(copies: int) -> str:
    """Return what the master runs every few minutes to keep `copies` copies of every volume.

    The replication of the volumes that have another one is set first; then the missing copies
    are made and the surplus ones purged, which also makes again the copies that were lost.
    """
    commands = (
        "lock",
        f"volume.configure.replication -replication={replication(copies)}",
        "volume.fix.replication -apply",
        "unlock",
    )
    return ";".join(commands)


def _environment(
    config_hash: str, proxy: ProxyEnv, topology: Topology, copies: int
) -> dict[str, str]:
    environment = {
        "_config_hash": config_hash,  # Restarts the service via pebble replan
        "https_proxy": proxy.https,
        "http_proxy": proxy.http,
        "no_proxy": _no_proxy(proxy, topology),
        "WEED_MASTER_VOLUME_GROWTH_COPY_OTHER": "1",
        "WEED_MASTER_VOLUME_GROWTH_COPY_1": "1",
        "WEED_MASTER_VOLUME_GROWTH_COPY_2": "1",
        "WEED_MASTER_VOLUME_GROWTH_COPY_3": "1",
    }
    if topology.is_master:
        # On the master only, so that a change of `copies` restarts pod 0 alone.
        environment["WEED_MASTER_MAINTENANCE_SCRIPTS"] = _maintenance_script(copies)
    return environment


def _no_proxy(proxy: ProxyEnv, topology: Topology) -> str:
    """Return the model's no_proxy plus the cluster's domain for the workload's internal calls."""
    entries = [entry.strip() for entry in proxy.no_proxy.split(",") if entry.strip()]
    domain = topology.domain
    if domain and not any(entry.lstrip(".") == domain for entry in entries):
        entries.append(f".{domain}")
    return ",".join(entries)


def _layer(config_hash: str, proxy: ProxyEnv, topology: Topology, copies: int) -> dict[str, Any]:
    return {
        "summary": "seaweedfs-k8s layer",
        "description": "seaweedfs-k8s layer",
        "services": {
            CONTAINER_NAME: {
                "override": "replace",
                "summary": "seaweedfs-k8s service",
                "command": _command(topology, copies),
                "startup": "enabled",
                "environment": _environment(config_hash, proxy, topology, copies),
            },
        },
        "checks": {
            "s3-online": {
                "override": "replace",
                "level": "ready",
                "threshold": 1,  # we do not want to miss a potential "recovered" event!
                "http": {
                    "url": f"http://localhost:{S3_PORT}",
                },
            },
        },
    }


# ---------------------------------------------------------------------------------------------
# Workload version
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KnownVersion:
    """A workload version number."""

    number: str

    @property
    def label(self) -> str:
        """Return the text to show as the workload version."""
        return self.number


@dataclass(frozen=True)
class UnknownVersion:
    """The workload version could not be determined."""

    @property
    def label(self) -> str:
        """Return the text to show as the workload version."""
        return ""


WorkloadVersion = KnownVersion | UnknownVersion


def parse_workload_version(output: str) -> WorkloadVersion:
    """Extract the version number from the output of `weed version`."""
    # Output looks like this:
    # version 30GB 3.97 76452ab59 linux amd64
    found = re.search(r"version.*\s(\d+\.\d+\.?\d*)", output)
    if found is None:
        return UnknownVersion()
    return KnownVersion(found.group(1))


# ---------------------------------------------------------------------------------------------
# Buckets and relation data: what to create
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RelationFact:
    """A relation, as seen by the charm."""

    id: int
    name: str
    active: bool  # False while the relation is being broken: still listed, but going away
    requested_bucket: str  # what the requirer asks for; empty if it has not asked (yet)
    published_bucket: str = ""  # the bucket in our app data; empty if not published yet


@dataclass(frozen=True)
class BucketFacts:
    """Everything the bucket decisions depend on."""

    config_bucket: str | None  # None if the `bucket` config option is not set
    endpoint_host: str  # the host at which the related apps reach the S3 endpoint: pod 0
    relations: tuple[RelationFact, ...]


# The keys of the s3-credentials relation data.
S3_BUCKET_KEY = "bucket"
S3_ENDPOINT_KEY = "endpoint"
S3_ACCESS_KEY = "access-key"
S3_SECRET_KEY = "secret-key"


@dataclass(frozen=True)
class S3Credentials:
    """The relation data of one relation: where its bucket is, and how to get in."""

    endpoint: str
    access_key: str
    secret_key: str
    bucket: str


def relation_data(credentials: S3Credentials) -> dict[str, str]:
    """Return the relation data that gives a requirer its bucket, sorted by key."""
    return {
        S3_ACCESS_KEY: credentials.access_key,
        S3_BUCKET_KEY: credentials.bucket,
        S3_ENDPOINT_KEY: credentials.endpoint,
        S3_SECRET_KEY: credentials.secret_key,
    }


@dataclass(frozen=True)
class BucketRequest:
    """A bucket to create."""

    name: str


@dataclass(frozen=True)
class Publication:
    """The relation data of one relation, to publish once its bucket exists."""

    relation_id: int
    credentials: S3Credentials
    previous_bucket: str = ""  # what the relation data holds now, if anything


_BUCKET_NAME_RULE = (
    "use 3-63 lowercase letters, digits, hyphens or dots, with no two dots in a row, "
    "starting and ending with a letter or digit"
)
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")


def _is_valid(name: str) -> bool:
    return bool(_BUCKET_NAME.fullmatch(name)) and ".." not in name


@dataclass(frozen=True)
class InvalidName:
    """The `bucket` config option, or the bucket a requirer asks for, is not a valid name.

    No request was made for it.
    """

    name: str

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return f"Invalid bucket name {self.name!r}: {_BUCKET_NAME_RULE}"


@dataclass(frozen=True)
class IgnoredName:
    """A requirer asks for an invalid bucket, but the `bucket` config option takes precedence."""

    relation_id: int
    name: str

    @property
    def message(self) -> str:
        """Return the text to log."""
        return (
            f"Ignoring invalid bucket name {self.name!r} from relation {self.relation_id}: "
            "the bucket config option is set and takes precedence"
        )


@dataclass(frozen=True)
class BucketPlan:
    """The buckets to create, the relation data to publish, and the names that are invalid."""

    requests: tuple[BucketRequest, ...]
    publications: tuple[Publication, ...]  # for the buckets to be created, once they exist
    invalid: tuple[InvalidName, ...]
    ignored: tuple[IgnoredName, ...] = ()  # invalid requests, overridden by the config option
    config_bucket: str | None = None  # set when valid, and therefore in effect


def plan_buckets(facts: BucketFacts) -> BucketPlan:
    """Return the buckets to create, and the relation data to publish once they exist.

    Every active relation is published the first of these buckets that is valid: the one of the
    `bucket` config option, because the admin wants it over anything else; the one the requirer
    asks for; one named after the relation. All of them are created, each once, whatever the
    number of reasons to: a requirer that is published another bucket still gets the one it asked
    for, and the one named after its relation.

    An invalid name the requirer asks for is a failure only when no config bucket is set. With
    one, the config bucket is what the relation gets, so the invalid request is ignored and
    logged instead.
    """
    names: dict[str, None] = {}  # in order of appearance, without repeats
    invalid: list[InvalidName] = []
    ignored: list[IgnoredName] = []

    config = facts.config_bucket
    if config is not None:
        if _is_valid(config):
            names[config] = None
        else:
            invalid.append(InvalidName(config))
            config = None

    publications: list[Publication] = []
    for relation in facts.relations:
        if not relation.active:
            continue
        derived = f"{relation.name}-{relation.id}"
        names[derived] = None
        requested = relation.requested_bucket
        if requested and _is_valid(requested):
            names[requested] = None
        elif requested:
            if config is not None:
                # The config bucket is what the relation gets, so the invalid request is moot.
                ignored.append(IgnoredName(relation.id, requested))
            else:
                invalid.append(InvalidName(requested))
            requested = ""
        credentials = S3Credentials(
            endpoint=f"http://{facts.endpoint_host}:{S3_PORT}",
            access_key="placeholder",
            secret_key="placeholder",
            bucket=config or requested or derived,
        )
        publications.append(
            Publication(relation.id, credentials, relation.published_bucket)
        )
    return BucketPlan(
        requests=tuple(BucketRequest(name) for name in names),
        publications=tuple(publications),
        invalid=tuple(invalid),
        ignored=tuple(ignored),
        config_bucket=config,
    )


# ---------------------------------------------------------------------------------------------
# Buckets and relation data: what came of it
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpReply:
    """The S3 endpoint answered with this HTTP status."""

    status: int


@dataclass(frozen=True)
class NoReply:
    """The S3 endpoint could not be reached."""

    reason: str


S3Response = HttpReply | NoReply


@dataclass(frozen=True)
class Attempt:
    """A bucket request, and what came back."""

    request: BucketRequest
    response: S3Response


@dataclass(frozen=True)
class BucketReady:
    """The bucket exists."""


@dataclass(frozen=True)
class Unreachable:
    """The S3 endpoint did not answer. It may well be starting."""

    request: BucketRequest
    reason: str

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return f"S3 endpoint unreachable: {self.reason}"


@dataclass(frozen=True)
class ServerError:
    """The S3 endpoint answered with a server error, or asked to be tried again later."""

    request: BucketRequest
    status: int

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return _cannot_create(self.request, self.status)


@dataclass(frozen=True)
class Rejected:
    """The S3 endpoint refused to create the bucket, and will go on refusing."""

    request: BucketRequest
    status: int

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return _cannot_create(self.request, self.status)


def _cannot_create(request: BucketRequest, status: int) -> str:
    return f"Cannot create bucket {request.name!r}: HTTP {status}"


TransientFailure = Unreachable | ServerError  # trying again may help
PermanentFailure = InvalidName | Rejected  # an admin has to act
BucketFailure = TransientFailure | PermanentFailure

# Client errors that say "try again later", not "no": the request itself is fine.
_RETRYABLE_CLIENT_ERRORS = frozenset({408, 429})


def judge_bucket(attempt: Attempt) -> BucketReady | BucketFailure:
    """Decide whether a bucket creation attempt left the bucket in place."""
    request, response = attempt.request, attempt.response
    if isinstance(response, NoReply):
        return Unreachable(request, response.reason)
    if 200 <= response.status < 300 or response.status == 409:  # 409: already exists
        return BucketReady()
    if response.status >= 500 or response.status in _RETRYABLE_CLIENT_ERRORS:
        return ServerError(request, response.status)
    return Rejected(request, response.status)


@dataclass(frozen=True)
class Settlement:
    """What to publish, what exists, and what went wrong, once the buckets were attempted."""

    publications: tuple[Publication, ...]  # those whose bucket exists
    failures: tuple[BucketFailure, ...]
    buckets: tuple[str, ...]  # the names of the buckets that exist
    in_effect: str = ""  # what the relations keep using when their new bucket failed


def _in_effect(plan: BucketPlan, existing: tuple[str, ...]) -> str:
    """Return what the relations keep using when a bucket that was to be theirs is missing."""
    stale = any(
        publication.credentials.bucket not in existing
        and publication.previous_bucket
        and publication.previous_bucket != publication.credentials.bucket
        for publication in plan.publications
    )
    if not stale:
        return ""
    config = plan.config_bucket
    config_missing = config is not None and config not in existing
    config_in_use = config is not None and any(
        publication.previous_bucket == config for publication in plan.publications
    )
    if config_missing and not config_in_use:
        return (
            f"the config bucket {config!r} is not in effect; "
            "the relations still use their previous buckets"
        )
    return "the relations still use their previous buckets"


def settle(plan: BucketPlan, attempts: tuple[Attempt, ...]) -> Settlement:
    """Turn bucket creation attempts into relation data to publish and failures to report.

    A later attempt at a request replaces the earlier ones. Every planned request must have been
    attempted: a missing one is a bug of the caller, and raises `KeyError`.
    """
    latest: dict[BucketRequest, S3Response] = {}
    for attempt in attempts:
        latest[attempt.request] = attempt.response

    existing: list[str] = []
    failures: list[BucketFailure] = list(plan.invalid)
    for request in plan.requests:
        verdict = judge_bucket(Attempt(request, latest[request]))
        if isinstance(verdict, BucketReady):
            existing.append(request.name)
        else:
            failures.append(verdict)
    publications = tuple(p for p in plan.publications if p.credentials.bucket in existing)
    buckets = tuple(existing)
    return Settlement(publications, tuple(failures), buckets, _in_effect(plan, buckets))


def settle_unreachable(plan: BucketPlan, reason: str) -> Settlement:
    """Settle without attempting: the S3 endpoint did not answer, so every request would fail."""
    return Settlement(
        publications=(),
        failures=(*plan.invalid, *(Unreachable(request, reason) for request in plan.requests)),
        buckets=(),
        in_effect=_in_effect(plan, ()),
    )


@dataclass(frozen=True)
class RetryNow:
    """Pause, then attempt these buckets again."""

    requests: tuple[BucketRequest, ...]
    number: int  # 1 for the first retry
    delay: float  # seconds to pause before the retry

    @property
    def message(self) -> str:
        """Return the text to show to the admin while waiting."""
        return f"Retrying bucket creation ({self.number}/{BUCKET_RETRIES})"


@dataclass(frozen=True)
class GiveUp:
    """Nothing is left to retry, or the retries are used up."""


def next_retry(settlement: Settlement, retries_done: int) -> RetryNow | GiveUp:
    """Decide whether to retry, and which buckets: only those whose failure may heal."""
    requests = tuple(
        failure.request for failure in settlement.failures if isinstance(failure, TransientFailure)
    )
    if not requests or retries_done >= BUCKET_RETRIES:
        return GiveUp()
    return RetryNow(requests, number=retries_done + 1, delay=BUCKET_RETRY_DELAY)


# ---------------------------------------------------------------------------------------------
# Unit state
# ---------------------------------------------------------------------------------------------


def summarize(failures: tuple[BucketFailure, ...]) -> str:
    """Return the text to show to the admin: each distinct message once, sorted."""
    return "; ".join(sorted({failure.message for failure in failures}))


def _with_note(message: str, note: str) -> str:
    return f"{message}; {note}" if note else message


@dataclass(frozen=True)
class WaitingForS3:
    """Some buckets could not be created, but the S3 endpoint may yet come up."""

    failures: tuple[TransientFailure, ...]
    in_effect: str = ""  # what the relations keep using when their new bucket failed

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return _with_note(summarize(self.failures), self.in_effect)


@dataclass(frozen=True)
class BucketsRejected:
    """Some buckets cannot be created, whatever the charm does."""

    failures: tuple[PermanentFailure, ...]
    in_effect: str = ""  # what the relations keep using when their new bucket failed

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return _with_note(summarize(self.failures), self.in_effect)


@dataclass(frozen=True)
class Healthy:
    """Nothing to report."""


@dataclass(frozen=True)
class WorkloadFailed:
    """The workload did not start, so the buckets were not attempted."""

    reason: str

    @property
    def message(self) -> str:
        """Return the text to show to the admin, on one line."""
        return f"Workload failed to start: {' '.join(self.reason.split())}"


WORKLOAD_RETRY_HINT = " (run reconcile to retry)"


def workload_failure(reason: str) -> WorkloadFailed:
    """Return the failure to show for a workload that did not start, with how to retry it."""
    return WorkloadFailed(f"{reason}{WORKLOAD_RETRY_HINT}")


# `WorkloadFailed`, `NotAssessed` and `NotServing` do double duty: they are what the hook
# produced (the outcome) and, unchanged, also what they say about the unit (its state); only a
# `Settlement` and a `Serving` have to be interpreted into a state.
@dataclass(frozen=True)
class NotAssessed:
    """This hook did not attempt the buckets, so nothing new is known about them."""


@dataclass(frozen=True)
class Serving:
    """The S3 endpoint of the unit answers; the buckets are the leader's to reconcile."""


@dataclass(frozen=True)
class NotServing:
    """The S3 endpoint of the unit did not answer, or answered without serving.

    It may well be starting. `unreachable` tells the two apart: no reply at all, or an HTTP
    error status.
    """

    reason: str
    unreachable: bool = True

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        if self.unreachable:
            return f"S3 endpoint unreachable: {self.reason}"
        return f"S3 endpoint not serving: {self.reason}"


def judge_serving(answer: S3Response) -> Serving | NotServing:
    """Decide whether the S3 endpoint serves: only a 2xx or 3xx reply counts.

    `wait_for_s3` stays broader on purpose: while the workload starts, an answer of any kind is
    progress. The status is stricter, so an endpoint that only answers errors is not Active.
    """
    match answer:
        case HttpReply(status=status) if 200 <= status < 400:
            return Serving()
        case HttpReply(status=status):
            return NotServing(f"HTTP {status}", unreachable=False)
        case NoReply(reason=reason):
            return NotServing(reason)
        case other:
            assert_never(other)


def after_settling(answer: S3Response, settlement: Settlement) -> Settlement | NotServing:
    """Prefer the bucket failures; otherwise say whether the endpoint serves.

    A settlement without failures stays one when the endpoint serves, so the reconcile action can
    report the buckets it left. An endpoint that only answers errors is not Active.
    """
    if settlement.failures:
        return settlement
    match judge_serving(answer):
        case Serving():
            return settlement
        case NotServing() as not_serving:
            return not_serving
        case other:
            assert_never(other)


@dataclass(frozen=True)
class AttemptBuckets:
    """The unit owns the buckets: attempt them, then settle what the endpoint answered."""

    answer: S3Response


@dataclass(frozen=True)
class JudgeServing:
    """The unit owns no buckets: only judge whether its endpoint serves."""

    answer: S3Response


ReadyStep = WorkloadFailed | AttemptBuckets | JudgeServing


def ready_step(owns_buckets: bool, answer: S3Response | WorkloadFailed) -> ReadyStep:
    """Return what to do with the answer of the workload step.

    Only the leader owns the buckets and the relation data, so only it attempts the buckets. A
    workload that did not start is reported as it is, whatever the unit owns.
    """
    if isinstance(answer, WorkloadFailed):
        return answer
    if owns_buckets:
        return AttemptBuckets(answer)
    return JudgeServing(answer)


HookOutcome = Settlement | WorkloadFailed | NotAssessed | Serving | NotServing
UnitState = (
    WaitingForPebble
    | WorkloadFailed
    | InvalidCopies
    | TooFewUnits
    | NotAssessed
    | NotServing
    | WaitingForS3
    | BucketsRejected
    | Healthy
)


def unit_state(
    unit: UnitFacts,
    outcome: HookOutcome,
    stored_failure: str | None = None,
) -> UnitState:
    """Return the state of the unit, given what is known about it in this hook.

    A workload failure from this hook is returned as it is. Otherwise, an invalid copies option
    is returned before a failure stored by a previous hook; the stored failure is shown until a
    reconcile replaces it, so that a later endpoint probe cannot hide why the last reconcile
    failed.
    """
    gated = gate(unit)
    if not isinstance(gated, Ready):
        return gated
    if isinstance(outcome, WorkloadFailed):
        return outcome
    # Computed from the facts, so shown on every hook and on every unit.
    copies = check_copies(unit.copies, unit.planned_units)
    if not isinstance(copies, CopiesOk):
        return copies
    if stored_failure is not None:
        return WorkloadFailed(stored_failure)
    match outcome:
        case NotAssessed() | NotServing():
            return outcome
        case Serving():
            return Healthy()
        case Settlement():
            return _settled_state(outcome)
        case other:
            assert_never(other)


def _settled_state(settlement: Settlement) -> WaitingForS3 | BucketsRejected | Healthy:
    permanent = tuple(f for f in settlement.failures if isinstance(f, PermanentFailure))
    if permanent:
        return BucketsRejected(permanent, settlement.in_effect)
    transient = tuple(f for f in settlement.failures if isinstance(f, TransientFailure))
    if transient:
        return WaitingForS3(transient, settlement.in_effect)
    return Healthy()


@dataclass(frozen=True)
class ShowBlocked:
    """An admin has to act."""

    message: str


@dataclass(frozen=True)
class ShowWaiting:
    """The unit is expected to heal by itself."""

    message: str


@dataclass(frozen=True)
class ShowActive:
    """The unit is healthy."""


@dataclass(frozen=True)
class KeepStatus:
    """Nothing new is known: leave the status as it was."""


UnitStatus = ShowBlocked | ShowWaiting | ShowActive | KeepStatus


def unit_status(state: UnitState) -> UnitStatus:
    """Return the status to show for the state of the unit."""
    match state:
        case WorkloadFailed() | InvalidCopies() | TooFewUnits() | BucketsRejected():
            return ShowBlocked(state.message)
        case WaitingForPebble() | WaitingForS3() | NotServing():
            return ShowWaiting(state.message)
        case NotAssessed():
            return KeepStatus()
        case Healthy():
            return ShowActive()
        case other:
            assert_never(other)


# ---------------------------------------------------------------------------------------------
# Reconcile action: what it reports
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportBuckets:
    """The reconcile action reports the buckets that exist."""

    buckets: tuple[str, ...]


@dataclass(frozen=True)
class FailAction:
    """The reconcile action fails with this message."""

    message: str


@dataclass(frozen=True)
class NothingToReport:
    """The reconcile action reports nothing."""


ActionResult = ReportBuckets | FailAction | NothingToReport


def action_result(state: UnitState, outcome: HookOutcome) -> ActionResult:
    """Return what the reconcile action reports for the state and outcome of the hook.

    A unit that owns no buckets has settled none, so it reports nothing even when healthy.
    """
    match state:
        case Healthy():
            if isinstance(outcome, Settlement):
                return ReportBuckets(outcome.buckets)
            return NothingToReport()
        case NotAssessed():
            return NothingToReport()
        case _:
            return FailAction(state.message)


# ---------------------------------------------------------------------------------------------
# Weed shell
# ---------------------------------------------------------------------------------------------

SHELL_TIMEOUT = 60  # seconds

# Not attached to a terminal, `weed shell` still prints the servers it connected to on its first
# line, and a prompt before each command it reads, and once more when its input ends.
_SHELL_HEADER = re.compile(r"master: [^\n]*\n")
_SHELL_PROMPT = "> "
# On stderr, besides what the commands say, it logs what it is doing, and prints dots.
_SHELL_LOG_LINE = re.compile(r"I\d{4} \d\d:\d\d:\d\d\.\d+ ")


@dataclass(frozen=True)
class ShellRequest:
    """A `weed shell` session to run in the workload container, and what to type into it."""

    argv: tuple[str, ...]
    stdin: str
    commands: int  # how many commands are in `stdin`
    timeout: float  # seconds


def _shell_argv(topology: Topology) -> tuple[str, ...]:
    """Return the `weed shell` command: the master is on pod 0, the filer is this unit's."""
    return (
        WEED_PATH,
        "shell",
        f"-master={topology.master_host}:{MASTER_PORT}",
        f"-filer=localhost:{FILER_PORT}",
    )


def _session(topology: Topology, commands: tuple[str, ...], timeout: float) -> ShellRequest:
    """Return the session that types the commands, one per line, into a `weed shell`."""
    return ShellRequest(
        _shell_argv(topology), "".join(f"{c}\n" for c in commands), len(commands), timeout
    )


@dataclass(frozen=True)
class NothingToRun:
    """The admin gave no command to run."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "No command given. Example: command='fs.tree /buckets'"


def plan_shell(command: str, topology: Topology) -> ShellRequest | NothingToRun:
    """Return the session that runs the commands, one per line, in a single `weed shell`.

    One session, not one per command, so that commands that depend on the session (`lock`)
    hold for those that follow.
    """
    lines = tuple(stripped for line in command.splitlines() if (stripped := line.strip()))
    if not lines:
        return NothingToRun()
    return _session(topology, lines, SHELL_TIMEOUT)


@dataclass(frozen=True)
class ShellRan:
    """The session ended, and this is what it printed."""

    stdout: str
    stderr: str


@dataclass(frozen=True)
class ShellFailed:
    """The session could not be run to its end."""

    reason: str

    @property
    def message(self) -> str:
        """Return the text to show to the admin, on one line."""
        return f"weed shell failed: {' '.join(self.reason.split())}"


ShellOutcome = ShellRan | ShellFailed


@dataclass(frozen=True)
class ShellReport:
    """What the commands printed, and what they said on stderr, without `weed shell`'s own."""

    output: str
    messages: str  # errors, but also notes such as "created bucket x"

    def to_results(self) -> dict[str, str]:
        """Return the action results; `messages` only if there are any."""
        return {"output": self.output, **({"messages": self.messages} if self.messages else {})}


def report_shell(request: ShellRequest, ran: ShellRan) -> ShellReport:
    """Strip what `weed shell` prints around the commands' own output."""
    return ShellReport(
        _printable(_shell_output(ran.stdout, request.commands)),
        _printable(_shell_messages(ran.stderr)),
    )


def _shell_output(stdout: str, commands: int) -> str:
    header = _SHELL_HEADER.match(stdout)
    body = stdout[header.end() :] if header else stdout
    # A prompt always comes before the first command and after the last, whatever they printed.
    body = body.removeprefix(_SHELL_PROMPT).removesuffix(_SHELL_PROMPT)
    # N commands leave N-1 prompts between their outputs. If there are more, a command printed a
    # prompt of its own and the prompts cannot be told apart: keep the output as it is.
    outputs = body.split(_SHELL_PROMPT)
    if len(outputs) != commands:
        return body
    # What a command printed may not end in a newline: keep it from running into the next one.
    return "".join(o if not o or o.endswith("\n") else f"{o}\n" for o in outputs)


def _shell_messages(stderr: str) -> str:
    lines = (line.lstrip(".").rstrip() for line in stderr.splitlines())
    return "\n".join(line for line in lines if line and not _SHELL_LOG_LINE.match(line))


def _printable(text: str) -> str:
    """Return the text so that `juju run` prints it as lines, not as one quoted string.

    Juju quotes a string that has a tab in it, or a space at the end of a line, and then shows
    its newlines as a backslash and an n. Neither tab nor trailing space carries meaning in what
    `weed shell` prints, but both are common in it. The indentation of the first line stays: it
    is part of the layout.
    """
    lines = (line.expandtabs().rstrip() for line in text.splitlines())
    return "\n".join(lines).strip("\n")


# ---------------------------------------------------------------------------------------------
# Departure: a unit that is removed moves its volumes to the units that stay
# ---------------------------------------------------------------------------------------------

VOLUME_FILES = "*.dat"  # the data files of the volumes, at the top of STORAGE_PATH
# The data files of the erasure-coded shards, at the top of STORAGE_PATH. `.ecx` and `.ecj` are
# the index and the deletion journal, and `.vif` the volume info: none of them holds data.
EC_SHARD_FILES = "*.ec[0-9][0-9]"
# A timed-out evacuation fails the hook; Juju retries it, and it goes on from the volumes left.
# One hour covers a large volume move; a hung session also holds the unit in maintenance that
# long, and the copies check makes a retried attempt safe.
EVACUATION_TIMEOUT = 3600  # seconds
# What non-interactive `weed shell` prints on stderr when a command fails (`processEachCmd` and
# `RunShell` of weed/shell/shell_liner.go); older weed exits 0 even then.
_SHELL_ERRORS = ("error: ", "unknown command: ", "cannot connect to master")
_DATA_NODE = re.compile(r"DataNode (\S+)")
_VOLUME = re.compile(r"\bvolume Id:(\d+),")


@dataclass(frozen=True)
class SessionDone:
    """Every command of the session went through."""


@dataclass(frozen=True)
class SessionFailed:
    """A weed shell session that changes the cluster did not go through."""

    reason: str  # on one line


@dataclass(frozen=True)
class StorageFiles:
    """What the storage of the unit holds, before it goes."""

    volumes: bool  # regular volume files
    ec_shards: bool  # erasure-coded shard files

    @property
    def any(self) -> bool:
        """Return whether the storage holds anything to move."""
        return self.volumes or self.ec_shards


@dataclass(frozen=True)
class UnknownStorage:
    """The workload container is not reachable: what the storage holds is unknown."""


Storage = StorageFiles | UnknownStorage


@dataclass(frozen=True)
class DepartureFacts:
    """What is known about the unit that is being removed."""

    remaining_units: int  # the planned units: those that stay
    storage: Storage  # what the storage holds; unknown if pebble is not reachable


@dataclass(frozen=True)
class NothingToEvacuate:
    """The application goes away with the unit: there is no unit to move the volumes to."""


@dataclass(frozen=True)
class UnitStays:
    """The unit is not one of the highest units: a scale-down removes only those.

    `data-storage-detaching` also fires when the storage of a unit that stays is detached. That
    is not supported: the unit would leave the cluster while the application keeps it.
    """

    ordinal: int
    planned_units: int

    @property
    def message(self) -> str:
        """Return the text to log, and to fail the hook with."""
        return (
            f"Volume evacuation failed: unit {self.ordinal} is not one of the highest units "
            f"(the application has {self.planned_units} planned); detaching the storage of a "
            "unit that stays is not supported"
        )


@dataclass(frozen=True)
class Evacuate:
    """Keep new volumes and writes off this unit, and move its volumes to the units that stay.

    Each unit that stays is a target in turn: `volumeServer.evacuate -target` moves what it can,
    and the next target takes what the previous one could not (no room, or a copy already there).
    """

    request: ShellRequest
    remaining_units: int

    @property
    def message(self) -> str:
        """Return the text to show to the admin while the volumes move."""
        return "Evacuating volumes to the units that stay"

    def failure(self, failed: SessionFailed) -> str:
        """Return the text to log, and to fail the hook with."""
        return f"Volume evacuation failed: {failed.reason}"


@dataclass(frozen=True)
class Leave:
    """Take the volume server of this unit out of the cluster.

    Nothing new lands on it until its pod is gone.
    """

    request: ShellRequest

    def failure(self, failed: SessionFailed) -> str:
        """Return the text to log."""
        return f"Leaving the cluster failed: {failed.reason}"


@dataclass(frozen=True)
class AllCopied:
    """Every volume left on this unit has a copy on a unit that stays."""


@dataclass(frozen=True)
class Stranded:
    """Volumes of this unit that no unit that stays has a copy of."""

    volume_ids: tuple[int, ...]  # sorted

    @property
    def message(self) -> str:
        """Return the text to log, and to fail the hook with."""
        ids = ", ".join(map(str, self.volume_ids))
        return f"Volume evacuation failed: no unit that stays has a copy of volume {ids}"


@dataclass(frozen=True)
class Unlisted:
    """The cluster does not list this unit's volume server: what it holds cannot be told."""

    @property
    def message(self) -> str:
        """Return the text to log, and to fail the hook with."""
        return "Volume evacuation failed: the volume server of this unit is not in the cluster"


@dataclass(frozen=True)
class EcShardsRemain:
    """EC shards of this unit are still on it after the evacuation: leaving would lose them."""

    @property
    def message(self) -> str:
        """Return the text to log, and to fail the hook with."""
        return "Volume evacuation failed: EC shards remain on the unit"

    @property
    def hint(self) -> str:
        """Return what the admin can do about the shards."""
        return (
            "Move the remaining EC shards with `ec.balance -apply`, or delete redundant copies "
            "with `ec.shard.unmount -volumeId=<id> -shardId=<ids> -delete -apply`; then let "
            "Juju retry."
        )


@dataclass(frozen=True)
class NoEcShards:
    """No EC shard of this unit is left on it."""


def judge_ec_shards(files: StorageFiles) -> NoEcShards | EcShardsRemain:
    """Decide whether any EC shard of this unit is still on it after the evacuation."""
    return EcShardsRemain() if files.ec_shards else NoEcShards()


def _volume_server(topology: Topology, ordinal: int) -> str:
    return f"{topology.pod_host(ordinal)}:{VOLUME_PORT}"


@dataclass(frozen=True)
class NeedsStorage:
    """The departure depends on what the storage holds: fetch it and plan."""


DepartureHead = NothingToEvacuate | UnitStays | WaitingForPebble | NeedsStorage
DeparturePlan = NothingToEvacuate | UnitStays | WaitingForPebble | Evacuate | Leave


def plan_departure_head(
    remaining_units: int, topology: Topology, pebble: PebbleConnection
) -> DepartureHead:
    """Return what the unit does before it goes, as far as the storage does not matter.

    Only the highest ordinals leave, as a scale-down removes them. A unit below the planned count
    stays, so detaching its storage is not supported and fails rather than taking its volume
    server out of the cluster.
    """
    if remaining_units == 0:
        return NothingToEvacuate()
    if topology.ordinal < remaining_units:
        return UnitStays(topology.ordinal, remaining_units)
    if isinstance(pebble, WaitingForPebble):
        return pebble
    return NeedsStorage()


def plan_departure(facts: DepartureFacts, topology: Topology) -> DeparturePlan:
    """Return what the unit does about its volumes before it goes.

    The cheap outcomes are in `plan_departure_head`; this also decides what the storage means.

    The units that stay are those of the ordinals below the planned units. Each is a target in
    turn, starting at the one of this unit's ordinal modulo their number, so that units that leave
    together start on different ones, and no volume is ever sent to another unit that leaves.
    `volumeServer.evacuate -target` moves everything it can to that target; `-skipNonMoveable`
    lets the next pass take what the target could not (no room, or a copy already there), and the
    check of the copies catches what no pass moved.

    EC shards are moved by the same `volumeServer.evacuate`; the caller checks afterwards that
    none are left on the unit.
    """
    storage = facts.storage
    pebble = WaitingForPebble() if isinstance(storage, UnknownStorage) else Connected()
    head = plan_departure_head(facts.remaining_units, topology, pebble)
    if not isinstance(head, NeedsStorage):
        return head
    if isinstance(storage, UnknownStorage):
        return WaitingForPebble()
    if not storage.any:
        return plan_leave(topology)

    remaining = facts.remaining_units
    me = _volume_server(topology, topology.ordinal)
    staying = tuple((topology.ordinal + i) % remaining for i in range(remaining))
    commands = (
        "lock",
        f"volumeServer.state -nodes {me} -maintenanceOn",
        *(
            f"volumeServer.evacuate -node {me} -target {_volume_server(topology, target)}"
            " -skipNonMoveable -apply"
            for target in staying
        ),
        "unlock",
    )
    return Evacuate(_session(topology, commands, EVACUATION_TIMEOUT), remaining)


def plan_leave(topology: Topology) -> Leave:
    """Return the session that takes the volume server of this unit out of the cluster.

    A session of its own: `weed shell` runs the next command after a failed one, so leaving
    after a failed evacuation would drop the node from the topology with volumes still on its
    disk, and no retry could evacuate it.
    """
    me = _volume_server(topology, topology.ordinal)
    commands = (
        "lock",
        f"volumeServer.state -nodes {me} -maintenanceOn",
        f"volumeServer.leave -node {me} -apply",
        "unlock",
    )
    return Leave(_session(topology, commands, SHELL_TIMEOUT))


def plan_copies_check(topology: Topology) -> ShellRequest:
    """Return the session that lists the volumes of every volume server of the cluster."""
    return _session(topology, ("volume.list",), SHELL_TIMEOUT)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def judge_session(outcome: ShellOutcome) -> SessionDone | SessionFailed:
    """Decide whether every command of a session went through.

    `weed shell` goes on to the next command after a failed one, and its exit code says so only
    in later versions: what it printed on stderr is looked at too.
    """
    match outcome:
        case ShellFailed(reason=reason):
            return SessionFailed(_one_line(reason))
        case ShellRan(stderr=stderr):
            lines = (line.lstrip(".").rstrip() for line in stderr.splitlines())
            errors = [line for line in lines if line.startswith(_SHELL_ERRORS)]
            return SessionFailed("; ".join(errors)) if errors else SessionDone()
        case other:
            assert_never(other)


def _volumes_by_node(listing: str) -> dict[str, set[int]]:
    """Return the ids of the volumes of each data node of a `volume.list` listing."""
    volumes: dict[str, set[int]] = {}
    node: set[int] | None = None
    for line in listing.splitlines():
        if found := _DATA_NODE.search(line):
            node = volumes.setdefault(found[1], set())
        elif node is not None and (found := _VOLUME.search(line)):
            node.add(int(found[1]))
    return volumes


def judge_copies(
    outcome: ShellOutcome, topology: Topology, remaining_units: int
) -> AllCopied | Stranded | Unlisted | SessionFailed:
    """Decide whether every volume left on this unit has a copy on a unit that stays."""
    if isinstance(outcome, ShellFailed):
        return SessionFailed(_one_line(outcome.reason))
    judged = judge_session(outcome)
    if isinstance(judged, SessionFailed):
        return judged

    volumes = _volumes_by_node(outcome.stdout)
    mine = volumes.get(_volume_server(topology, topology.ordinal))
    if mine is None:
        return Unlisted()
    kept: set[int] = set()
    for ordinal in range(remaining_units):
        kept |= volumes.get(_volume_server(topology, ordinal), set())
    stranded = sorted(mine - kept)
    return Stranded(tuple(stranded)) if stranded else AllCopied()
