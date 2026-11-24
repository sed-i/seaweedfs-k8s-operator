"""Functional core of the SeaweedFS charm.

Pure decisions only: no I/O, no `ops` objects, no mutation of inputs. The charm (`charm.py`) is the
imperative shell: it fetches facts into the plain data types below, calls these functions, and
applies the results.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Tuple, Union

from config import Config

CONTAINER_NAME = "seaweedfs"
RELATION_NAME = "s3-credentials"
STORAGE_PATH = "/data"
CONFIG_PATH = "/config/s3.json"
S3_PORT = 8333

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

    config_path: str
    config_text: str
    layer_label: str
    layer: Dict[str, Any]


def plan_workload(proxy: ProxyEnv) -> WorkloadPlan:
    """Return the config file and pebble layer the workload should run with."""
    config_text = Config().build()
    # Changing the config must restart the service: the hash goes into its environment.
    config_hash = hashlib.sha512(config_text.encode()).hexdigest()
    return WorkloadPlan(
        config_path=CONFIG_PATH,
        config_text=config_text,
        layer_label=CONTAINER_NAME,
        layer=_layer(config_hash, proxy),
    )


def _layer(config_hash: str, proxy: ProxyEnv) -> Dict[str, Any]:
    return {
        "summary": "seaweedfs-k8s layer",
        "description": "seaweedfs-k8s layer",
        "services": {
            CONTAINER_NAME: {
                "override": "replace",
                "summary": "seaweedfs-k8s service",
                "command": (
                    "/usr/bin/weed server -filer -filer.maxMB=64 "
                    f"-dir={STORAGE_PATH} "
                    f"-s3 -s3.config={CONFIG_PATH} "
                    "-ip.bind=0.0.0.0 "
                    "-master.electionTimeout 1s "
                    "-master.volumeSizeLimitMB=1024 "
                    "-volume.max=0"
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
class VersionOutput:
    """Output of `weed version`."""

    text: str


@dataclass(frozen=True)
class VersionUnavailable:
    """`weed version` could not be run."""


VersionProbe = Union[VersionOutput, VersionUnavailable]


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


WorkloadVersion = Union[KnownVersion, UnknownVersion]


def parse_workload_version(probe: VersionProbe) -> WorkloadVersion:
    """Extract the version number from the output of `weed version`."""
    if isinstance(probe, VersionUnavailable):
        return UnknownVersion()

    # Output looks like this:
    # version 30GB 3.97 76452ab59 linux amd64
    match = re.search(r"version.*\s(\d+\.\d+\.?\d*)", probe.text)
    if match is None:
        return UnknownVersion()
    return KnownVersion(match.group(1))


# ---------------------------------------------------------------------------------------------
# Buckets and relation data
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RelationFact:
    """A relation, as seen by the charm."""

    id: int
    name: str
    active: bool  # False while the relation is being broken: still listed, but going away


@dataclass(frozen=True)
class BucketFacts:
    """Everything the bucket decisions depend on."""

    is_leader: bool
    pebble_reachable: bool
    config_bucket: str
    relations: Tuple[RelationFact, ...]
    endpoint_host: str


@dataclass(frozen=True)
class ConfigBucket:
    """The bucket named by the `bucket` config option."""

    name: str


@dataclass(frozen=True)
class RelationBucket:
    """The bucket of one relation, and the relation data to publish once the bucket exists."""

    name: str
    relation_id: int
    data: Tuple[Tuple[str, str], ...]  # sorted (key, value) pairs


BucketRequest = Union[ConfigBucket, RelationBucket]


def plan_buckets(facts: BucketFacts) -> Tuple[BucketRequest, ...]:
    """Return the buckets to create; empty if this unit has nothing to do."""
    if not (facts.is_leader and facts.pebble_reachable):
        return ()

    requests: List[BucketRequest] = [ConfigBucket(facts.config_bucket)]
    for relation in facts.relations:
        if not relation.active:
            continue
        name = f"{relation.name}-{relation.id}"
        data = {
            "endpoint": f"http://{facts.endpoint_host}:{S3_PORT}",
            "access-key": "placeholder",
            "secret-key": "placeholder",
            "bucket": name,
        }
        requests.append(RelationBucket(name, relation.id, tuple(sorted(data.items()))))
    return tuple(requests)


@dataclass(frozen=True)
class HttpReply:
    """The S3 endpoint answered with this HTTP status."""

    status: int


@dataclass(frozen=True)
class NoReply:
    """The S3 endpoint could not be reached."""

    reason: str


BucketResponse = Union[HttpReply, NoReply]


@dataclass(frozen=True)
class Attempt:
    """A bucket request, and what came back."""

    request: BucketRequest
    response: BucketResponse


@dataclass(frozen=True)
class BucketReady:
    """The bucket exists."""


@dataclass(frozen=True)
class BucketFailed:
    """The bucket could not be created."""

    reason: str


def judge_bucket(attempt: Attempt) -> Union[BucketReady, BucketFailed]:
    """Decide whether a bucket creation attempt left the bucket in place."""
    response = attempt.response
    if isinstance(response, NoReply):
        return BucketFailed(f"S3 endpoint unreachable: {response.reason}")
    if 200 <= response.status < 300 or response.status == 409:  # 409: already exists
        return BucketReady()
    return BucketFailed(f"Cannot create bucket {attempt.request.name!r}: HTTP {response.status}")


@dataclass(frozen=True)
class Publication:
    """Relation data to write, for a relation whose bucket exists."""

    relation_id: int
    data: Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class Settlement:
    """What to publish, and what went wrong, once the buckets were attempted."""

    publications: Tuple[Publication, ...]
    failures: Tuple[str, ...]  # distinct, sorted


def settle(attempts: Tuple[Attempt, ...]) -> Settlement:
    """Turn bucket creation attempts into relation data to publish and failures to report."""
    publications: List[Publication] = []
    failures = set()
    for attempt in attempts:
        verdict = judge_bucket(attempt)
        if isinstance(verdict, BucketFailed):
            failures.add(verdict.reason)
        elif isinstance(attempt.request, RelationBucket):
            publications.append(Publication(attempt.request.relation_id, attempt.request.data))
    return Settlement(tuple(publications), tuple(sorted(failures)))


# ---------------------------------------------------------------------------------------------
# Unit state
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WaitingForPebble:
    """The workload container is not reachable."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "Waiting for Pebble"


@dataclass(frozen=True)
class BucketsFailing:
    """Some buckets could not be created."""

    failures: Tuple[str, ...]

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return "; ".join(self.failures)


@dataclass(frozen=True)
class Healthy:
    """Nothing to report."""

    @property
    def message(self) -> str:
        """Return the text to show to the admin."""
        return ""


UnitState = Union[WaitingForPebble, BucketsFailing, Healthy]


def unit_state(pebble_reachable: bool, failures: Tuple[str, ...]) -> UnitState:
    """Return the state of the unit, given what is known about it in this hook."""
    if not pebble_reachable:
        return WaitingForPebble()
    if failures:
        return BucketsFailing(failures)
    return Healthy()


@dataclass(frozen=True)
class Done:
    """The hook has nothing more to do."""


@dataclass(frozen=True)
class RetryHook:
    """The hook should fail, so that Juju retries it."""

    reason: str


def pebble_ready_verdict(failures: Tuple[str, ...]) -> Union[Done, RetryHook]:
    """Decide how `pebble-ready` ends. The workload may just be slow to start, so retry."""
    if failures:
        return RetryHook(f"Provisioning failed: {'; '.join(failures)}")
    return Done()
