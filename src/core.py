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

from config import Config

CONTAINER_NAME = "seaweedfs"
RELATION_NAME = "s3-credentials"
STORAGE_PATH = "/data"
CONFIG_PATH = "/config/s3.json"
S3_PORT = 8333
WEED_PATH = "/usr/bin/weed"
# The ports `weed server` listens on by default; the layer does not override them.
MASTER_PORT = 9333
FILER_PORT = 8888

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
    """Scaling is not supported: only the leader unit does anything."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "Idle: only the leader unit is active"


Leadership = Leader | NotLeader


@dataclass(frozen=True)
class ScaledOut:
    """Scaling is not supported: each unit has its own store, so more than one would diverge."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "Scaling not supported: scale to 1 unit"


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
    planned_units: int  # how many units the application is scaled to


@dataclass(frozen=True)
class Ready:
    """The unit can act: it is the only unit, it is the leader, and its container is reachable."""


def gate(unit: UnitFacts) -> ScaledOut | NotLeader | WaitingForPebble | Ready:
    """Return whether the unit can act in this hook, whatever the event, and if not, why not."""
    if unit.planned_units > 1:
        return ScaledOut()
    if isinstance(unit.leadership, NotLeader):
        return unit.leadership
    if isinstance(unit.pebble, WaitingForPebble):
        return unit.pebble
    return Ready()


@dataclass(frozen=True)
class ReconcileAll:
    """Configure and start the workload, wait until it serves, then reconcile the buckets.

    For the hooks after which the workload may be missing or out of date. It overrides what an
    admin did to the workload by hand (stopping a service, editing the config file).
    """


@dataclass(frozen=True)
class ReconcileBuckets:
    """Probe the S3 endpoint once, then reconcile the buckets; leave the workload alone."""


Scope = ReconcileAll | ReconcileBuckets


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


def plan_workload(proxy: ProxyEnv) -> WorkloadPlan:
    """Return the config file and pebble layer the workload should run with."""
    config_text = Config().build()
    # Changing the config must restart the service: the hash goes into its environment.
    config_hash = hashlib.sha512(config_text.encode()).hexdigest()
    layer_json = json.dumps(_layer(config_hash, proxy), sort_keys=True)
    return WorkloadPlan(config_text=config_text, layer_json=layer_json)


def _layer(config_hash: str, proxy: ProxyEnv) -> dict[str, Any]:
    return {
        "summary": "seaweedfs-k8s layer",
        "description": "seaweedfs-k8s layer",
        "services": {
            CONTAINER_NAME: {
                "override": "replace",
                "summary": "seaweedfs-k8s service",
                "command": (
                    f"{WEED_PATH} server -filer -filer.maxMB=64 "
                    f"-dir={STORAGE_PATH} "
                    f"-s3 -s3.config={CONFIG_PATH} "
                    "-ip.bind=0.0.0.0 "
                    "-master.electionTimeout 1s "
                    "-master.volumeSizeLimitMB=1024 "
                    f"-volume.max={MAX_VOLUME_COUNT}"
                ),
                "startup": "enabled",
                "environment": {
                    "_config_hash": config_hash,  # Restarts the service via pebble replan
                    "https_proxy": proxy.https,
                    "http_proxy": proxy.http,
                    "no_proxy": proxy.no_proxy,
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


@dataclass(frozen=True)
class BucketFacts:
    """Everything the bucket decisions depend on."""

    config_bucket: str | None  # None if the `bucket` config option is not set
    endpoint_host: str  # the host at which the related apps reach the S3 endpoint
    relations: tuple[RelationFact, ...]


@dataclass(frozen=True)
class S3Credentials:
    """The relation data of one relation: where its bucket is, and how to get in."""

    endpoint: str
    access_key: str
    secret_key: str
    bucket: str


@dataclass(frozen=True)
class BucketRequest:
    """A bucket to create."""

    name: str


@dataclass(frozen=True)
class Publication:
    """The relation data of one relation, to publish once its bucket exists."""

    relation_id: int
    credentials: S3Credentials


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
class BucketPlan:
    """The buckets to create, the relation data to publish, and the names that are invalid."""

    requests: tuple[BucketRequest, ...]
    publications: tuple[Publication, ...]  # for the buckets to be created, once they exist
    invalid: tuple[InvalidName, ...]


def plan_buckets(facts: BucketFacts) -> BucketPlan:
    """Return the buckets to create, and the relation data to publish once they exist.

    Every active relation is published the first of these buckets that is valid: the one of the
    `bucket` config option, because the admin wants it over anything else; the one the requirer
    asks for; one named after the relation. All of them are created, each once, whatever the
    number of reasons to: a requirer that is published another bucket still gets the one it asked
    for, and the one named after its relation.
    """
    names: dict[str, None] = {}  # in order of appearance, without repeats
    invalid: list[InvalidName] = []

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
            invalid.append(InvalidName(requested))
            requested = ""
        credentials = S3Credentials(
            endpoint=f"http://{facts.endpoint_host}:{S3_PORT}",
            access_key="placeholder",
            secret_key="placeholder",
            bucket=config or requested or derived,
        )
        publications.append(Publication(relation.id, credentials))
    return BucketPlan(
        tuple(BucketRequest(name) for name in names), tuple(publications), tuple(invalid)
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
    return Settlement(publications, tuple(failures), tuple(existing))


def settle_unreachable(plan: BucketPlan, reason: str) -> Settlement:
    """Settle without attempting: the S3 endpoint did not answer, so every request would fail."""
    return Settlement(
        publications=(),
        failures=(*plan.invalid, *(Unreachable(request, reason) for request in plan.requests)),
        buckets=(),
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


@dataclass(frozen=True)
class WaitingForS3:
    """Some buckets could not be created, but the S3 endpoint may yet come up."""

    failures: tuple[TransientFailure, ...]

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return summarize(self.failures)


@dataclass(frozen=True)
class BucketsRejected:
    """Some buckets cannot be created, whatever the charm does."""

    failures: tuple[PermanentFailure, ...]

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return summarize(self.failures)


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


# `WorkloadFailed` and `NotAssessed` do double duty: they are what the hook produced (the
# outcome) and, unchanged, also what they say about the unit (its state); only a `Settlement`
# has to be interpreted into a state.
@dataclass(frozen=True)
class NotAssessed:
    """This hook did not attempt the buckets, so nothing new is known about them."""



HookOutcome = Settlement | WorkloadFailed | NotAssessed
UnitState = (
    ScaledOut
    | NotLeader
    | WaitingForPebble
    | WorkloadFailed
    | NotAssessed
    | WaitingForS3
    | BucketsRejected
    | Healthy
)


def unit_state(unit: UnitFacts, outcome: HookOutcome) -> UnitState:
    """Return the state of the unit, given what is known about it in this hook."""
    gated = gate(unit)
    if not isinstance(gated, Ready):
        return gated
    if isinstance(outcome, WorkloadFailed | NotAssessed):
        return outcome

    permanent = tuple(f for f in outcome.failures if isinstance(f, PermanentFailure))
    if permanent:
        return BucketsRejected(permanent)
    transient = tuple(f for f in outcome.failures if isinstance(f, TransientFailure))
    if transient:
        return WaitingForS3(transient)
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
        case ScaledOut() | NotLeader() | WorkloadFailed() | BucketsRejected():
            return ShowBlocked(state.message)
        case WaitingForPebble() | WaitingForS3():
            return ShowWaiting(state.message)
        case NotAssessed():
            return KeepStatus()
        case Healthy():
            return ShowActive()
        case other:
            assert_never(other)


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


@dataclass(frozen=True)
class NothingToRun:
    """The admin gave no command to run."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "No command given. Example: command='fs.tree /buckets'"


def plan_shell(command: str) -> ShellRequest | NothingToRun:
    """Return the session that runs the commands, one per line, in a single `weed shell`.

    One session, not one per command, so that commands that depend on the session (`lock`)
    hold for those that follow.
    """
    lines = tuple(stripped for line in command.splitlines() if (stripped := line.strip()))
    if not lines:
        return NothingToRun()
    argv = (
        WEED_PATH,
        "shell",
        f"-master=localhost:{MASTER_PORT}",
        f"-filer=localhost:{FILER_PORT}",
    )
    return ShellRequest(argv, "".join(f"{line}\n" for line in lines), len(lines))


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
